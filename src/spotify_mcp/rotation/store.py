"""SQLite persistence for rotations: stdlib sqlite3, one file, parameterized SQL only. No Spotify,
no FastMCP, so it stays a leaf module like errors.py.

daily_tracks is the source of truth for everything play-related. A track's play count and last
appearance are derived from it on every read (plus the count_offset a new song starts with), never
cached, so force-regenerating or deactivating a track can never leave a stale counter. Dry runs
are not stored. Across rotations it is the play ledger of the global counts too, with list_plays
for the hand-built lists counted by hand. Dates are ISO strings in the rotation's time zone;
timestamps are UTC ISO."""

from __future__ import annotations

import datetime as dt
import json
import os
import sqlite3
import stat
from pathlib import Path
from typing import Any

Row = dict[str, Any]

DEFAULT_PATH = "data/rotation.db"  # relative to the working directory (the repo root under systemd)

SCHEMA = """
CREATE TABLE IF NOT EXISTS rotations (
    id TEXT PRIMARY KEY,
    config TEXT NOT NULL                 -- JSON, see defaults.py
);
CREATE TABLE IF NOT EXISTS pool (
    rotation_id TEXT NOT NULL,
    track_id TEXT NOT NULL,
    uri TEXT NOT NULL,
    title TEXT NOT NULL,
    artists TEXT NOT NULL,               -- JSON list
    primary_artist TEXT NOT NULL,
    isrc TEXT,
    duration_ms INTEGER,
    movement INTEGER NOT NULL,
    src_position INTEGER NOT NULL,
    source TEXT NOT NULL,                -- 'Vol I' .. 'Vol VI' or 'new'
    added_on TEXT NOT NULL,
    debut_on TEXT,                       -- the date it must appear in the daily playlist, if any
    active INTEGER NOT NULL DEFAULT 1,
    count_offset INTEGER NOT NULL DEFAULT 0,
    note TEXT,
    title_key TEXT NOT NULL,             -- normalized 'title|primary artist' for dedup
    release_year INTEGER,                -- album release year; 0 = looked up, unknown; NULL = not yet
    lang TEXT,                           -- ISO 639-1 language of the lyrics, set by Claude
    PRIMARY KEY (rotation_id, track_id)
);
CREATE INDEX IF NOT EXISTS pool_by_key ON pool (rotation_id, title_key);
CREATE TABLE IF NOT EXISTS daily_runs (
    rotation_id TEXT NOT NULL,
    run_date TEXT NOT NULL,
    playlist_id TEXT NOT NULL,
    playlist_name TEXT NOT NULL,
    rule_report TEXT NOT NULL,           -- JSON
    relaxations TEXT NOT NULL,           -- JSON list
    created_at TEXT NOT NULL,
    playlist_removed_at TEXT,            -- set when retention unfollowed the playlist
    PRIMARY KEY (rotation_id, run_date)
);
CREATE TABLE IF NOT EXISTS daily_tracks (
    rotation_id TEXT NOT NULL,
    run_date TEXT NOT NULL,
    position INTEGER NOT NULL,
    track_id TEXT NOT NULL,
    movement INTEGER NOT NULL,
    gap_at_pick INTEGER,                 -- NULL if the track had never played
    bucket TEXT NOT NULL,                -- A gap 3-4, B gap 5, C gap 6-7, F rested, debut
    list_track_id TEXT,                  -- the recording on the dated list, once since replaced
    PRIMARY KEY (rotation_id, run_date, position)
);
CREATE INDEX IF NOT EXISTS daily_tracks_by_track ON daily_tracks (rotation_id, track_id, run_date);
CREATE TABLE IF NOT EXISTS pool_events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    rotation_id TEXT NOT NULL,
    track_id TEXT NOT NULL,
    event TEXT NOT NULL,                 -- added, deactivated, reactivated, updated, quarantined,
                                         -- replaced
    at TEXT NOT NULL,
    actor TEXT NOT NULL,
    reason TEXT
);
CREATE TABLE IF NOT EXISTS library_index (
    playlist_id TEXT NOT NULL,
    playlist_name TEXT NOT NULL,
    track_id TEXT NOT NULL,
    isrc TEXT,
    norm_key TEXT NOT NULL,
    PRIMARY KEY (playlist_id, track_id)
);
CREATE INDEX IF NOT EXISTS library_index_by_key ON library_index (norm_key);
CREATE TABLE IF NOT EXISTS list_plays (    -- hand-built lists counted as plays (global counts)
    playlist_id TEXT NOT NULL,
    playlist_name TEXT NOT NULL,
    play_date TEXT NOT NULL,
    position INTEGER NOT NULL,
    track_id TEXT NOT NULL,
    isrc TEXT,
    title TEXT NOT NULL,
    artists TEXT NOT NULL,               -- JSON list
    counted_at TEXT NOT NULL,
    PRIMARY KEY (playlist_id, position)
);
CREATE TABLE IF NOT EXISTS meta (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
);
"""


def _now() -> str:
    return dt.datetime.now(dt.UTC).replace(microsecond=0).isoformat()


def file_mode(path: str | Path) -> int:
    """0o660 when the database directory is group-shared (setgid, as the VPS data root is since the
    window runner may act in the service's group), else 0o600: listening history is private either
    way — never world-readable. -wal/-shm inherit the database's mode."""
    parent = Path(path).parent
    try:
        shared = bool(parent.stat().st_mode & stat.S_ISGID)
    except OSError:
        shared = False
    return 0o660 if shared else 0o600


class Store:
    def __init__(self, path: str = ":memory:"):
        self._path = path
        if path != ":memory:":
            Path(path).parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        self._db = sqlite3.connect(path, check_same_thread=False)
        self._db.row_factory = sqlite3.Row
        if path != ":memory:":
            os.chmod(path, file_mode(path))
            self._db.execute("PRAGMA journal_mode=WAL")
        self._db.executescript(SCHEMA)
        self._migrate()

    # Columns added after the first release: CREATE TABLE IF NOT EXISTS leaves an existing table
    # as it is, so they are added here. Constant identifiers only (DDL takes no parameters).
    _ADDED_COLUMNS = (
        ("pool", "release_year", "INTEGER"),
        ("pool", "lang", "TEXT"),
        ("daily_tracks", "list_track_id", "TEXT"),
    )

    def _migrate(self) -> None:
        for table, column, kind in self._ADDED_COLUMNS:
            have = {r["name"] for r in self._db.execute(f"PRAGMA table_info({table})")}
            if column not in have:
                with self._db:
                    self._db.execute(f"ALTER TABLE {table} ADD COLUMN {column} {kind}")

    def snapshot(self, label: str) -> str | None:
        """Copy the whole database next to itself (rotation.<utc stamp>.<label>.bak.db) before a
        destructive operation. None for an in-memory store."""
        if self._path == ":memory:":
            return None
        src = Path(self._path)
        stamp = dt.datetime.now(dt.UTC).strftime("%Y%m%dT%H%M%SZ")
        dest = src.with_name(f"{src.stem}.{stamp}.{label}.bak.db")
        self._db.execute("VACUUM INTO ?", (str(dest),))
        os.chmod(dest, file_mode(dest))
        return str(dest)

    def get_config(self, rotation_id: str) -> dict[str, Any] | None:
        row = self._db.execute("SELECT config FROM rotations WHERE id=?", (rotation_id,)).fetchone()
        return json.loads(row["config"]) if row else None

    def put_config(self, rotation_id: str, config: dict[str, Any]) -> None:
        with self._db:
            self._db.execute(
                "INSERT INTO rotations (id, config) VALUES (?, ?) "
                "ON CONFLICT(id) DO UPDATE SET config=excluded.config",
                (rotation_id, json.dumps(config)),
            )

    # ---- pool ---------------------------------------------------------------

    @staticmethod
    def _pool_row(r: sqlite3.Row) -> Row:
        d = dict(r)
        d["artists"] = json.loads(d["artists"])
        d["active"] = bool(d["active"])
        return d

    def pool(self, rotation_id: str, active_only: bool = False) -> list[Row]:
        sql = "SELECT * FROM pool WHERE rotation_id=?"
        if active_only:
            sql += " AND active=1"
        rows = self._db.execute(sql + " ORDER BY track_id", (rotation_id,)).fetchall()
        return [self._pool_row(r) for r in rows]

    def pool_track(self, rotation_id: str, track_id: str) -> Row | None:
        r = self._db.execute(
            "SELECT * FROM pool WHERE rotation_id=? AND track_id=?", (rotation_id, track_id)
        ).fetchone()
        return self._pool_row(r) if r else None

    def pool_match(
        self,
        rotation_id: str,
        track_id: str,
        isrc: str | None,
        norm_key: str,
        other_than: str = "",
    ) -> Row | None:
        """The pool row that is the same song: by id, ISRC, or normalized title + primary artist.
        other_than: a track id whose own row does not count."""
        r = self._db.execute(
            "SELECT p.* FROM pool p WHERE p.rotation_id=? AND p.track_id<>? AND (p.track_id=? "
            "OR (p.isrc IS NOT NULL AND p.isrc=?) OR p.title_key=?) LIMIT 1",
            (rotation_id, other_than, track_id, isrc, norm_key),
        ).fetchone()
        return self._pool_row(r) if r else None

    @staticmethod
    def _pool_params(rotation_id: str, row: Row) -> tuple[Any, ...]:
        return (
            rotation_id,
            row["track_id"],
            row["uri"],
            row["title"],
            json.dumps(row["artists"]),
            row["primary_artist"],
            row.get("isrc"),
            row.get("duration_ms"),
            row["movement"],
            row["src_position"],
            row["source"],
            row["added_on"],
            row.get("debut_on"),
            1 if row.get("active", True) else 0,
            row.get("count_offset", 0),
            row.get("note"),
            row["title_key"],
            row.get("release_year"),
            row.get("lang"),
        )

    _POOL_INSERT = (
        "INSERT INTO pool (rotation_id, track_id, uri, title, artists, primary_artist, isrc, "
        "duration_ms, movement, src_position, source, added_on, debut_on, active, count_offset, "
        "note, title_key, release_year, lang) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)"
    )
    _EVENT_INSERT = (
        "INSERT INTO pool_events (rotation_id, track_id, event, at, actor, reason) "
        "VALUES (?,?,?,?,?,?)"
    )

    def add_pool_track(self, rotation_id: str, row: Row) -> None:
        with self._db:
            self._db.execute(self._POOL_INSERT, self._pool_params(rotation_id, row))

    def add_pool_tracks(
        self,
        rotation_id: str,
        rows: list[Row],
        events: list[tuple[str, str, str, str | None]],
        clear: bool = False,
    ) -> dict[str, int]:
        """Insert many pool rows and their (track_id, event, actor, reason) events in ONE
        transaction, optionally wiping the rotation's pool and history first, so a failure
        half-way leaves the previous state untouched. Returns the rows cleared."""
        now = _now()
        with self._db:
            cleared = self._clear(rotation_id) if clear else {}
            self._db.executemany(
                self._POOL_INSERT, [self._pool_params(rotation_id, r) for r in rows]
            )
            self._db.executemany(
                self._EVENT_INSERT, [(rotation_id, t, e, now, a, r) for t, e, a, r in events]
            )
        return cleared

    def update_pool_track(self, rotation_id: str, track_id: str, changes: Row) -> None:
        """Change a track's movement, note, language and/or release year."""
        sets = {
            "movement": "movement=?",
            "note": "note=?",
            "lang": "lang=?",
            "release_year": "release_year=?",
        }
        unknown = set(changes) - set(sets)
        if unknown:
            raise ValueError(f"not updatable: {sorted(unknown)}")
        if not changes:
            return
        with self._db:
            self._db.execute(
                "UPDATE pool SET "
                + ", ".join(sets[k] for k in changes)
                + " WHERE rotation_id=? AND track_id=?",
                (*changes.values(), rotation_id, track_id),
            )

    def replace_pool_track(
        self, rotation_id: str, old_id: str, new: Row, actor: str, reason: str
    ) -> None:
        """Give a pool track another recording, in one transaction: the row takes the new id and
        recording fields, its runs and events follow it, and each run keeps in list_track_id the
        recording its dated list was made with."""
        with self._db:
            self._db.execute(
                "UPDATE pool SET track_id=?, uri=?, title=?, artists=?, primary_artist=?, isrc=?, "
                "duration_ms=?, title_key=?, release_year=? WHERE rotation_id=? AND track_id=?",
                (
                    new["track_id"],
                    new["uri"],
                    new["title"],
                    json.dumps(new["artists"]),
                    new["primary_artist"],
                    new.get("isrc"),
                    new.get("duration_ms"),
                    new["title_key"],
                    new.get("release_year"),
                    rotation_id,
                    old_id,
                ),
            )
            self._db.execute(  # SET reads the old values: list_track_id keeps the first recording
                "UPDATE daily_tracks SET list_track_id=COALESCE(list_track_id, track_id), "
                "track_id=? WHERE rotation_id=? AND track_id=?",
                (new["track_id"], rotation_id, old_id),
            )
            self._db.execute(
                "UPDATE pool_events SET track_id=? WHERE rotation_id=? AND track_id=?",
                (new["track_id"], rotation_id, old_id),
            )
            self._db.execute(
                self._EVENT_INSERT,
                (rotation_id, new["track_id"], "replaced", _now(), actor, reason),
            )

    def _clear(self, rotation_id: str) -> dict[str, int]:
        """Delete a rotation's pool, runs, tracks and events inside the caller's transaction."""
        return {
            "daily_tracks": self._db.execute(
                "DELETE FROM daily_tracks WHERE rotation_id=?", (rotation_id,)
            ).rowcount,
            "daily_runs": self._db.execute(
                "DELETE FROM daily_runs WHERE rotation_id=?", (rotation_id,)
            ).rowcount,
            "pool_events": self._db.execute(
                "DELETE FROM pool_events WHERE rotation_id=?", (rotation_id,)
            ).rowcount,
            "pool": self._db.execute(
                "DELETE FROM pool WHERE rotation_id=?", (rotation_id,)
            ).rowcount,
        }

    def clear_rotation_data(self, rotation_id: str) -> dict[str, int]:
        """Delete a rotation's pool, runs, tracks and events (not its config). Returns row counts."""
        with self._db:
            return self._clear(rotation_id)

    def delete_rotation(self, rotation_id: str) -> dict[str, int]:
        """Remove a rotation entirely, in one transaction."""
        with self._db:
            counts = self._clear(rotation_id)
            self._db.execute("DELETE FROM rotations WHERE id=?", (rotation_id,))
        return counts

    def counts(self, rotation_id: str) -> dict[str, int]:
        return {
            "pool": self._db.execute(
                "SELECT COUNT(*) FROM pool WHERE rotation_id=?", (rotation_id,)
            ).fetchone()[0],
            "daily_runs": self._db.execute(
                "SELECT COUNT(*) FROM daily_runs WHERE rotation_id=?", (rotation_id,)
            ).fetchone()[0],
        }

    def set_active(self, rotation_id: str, track_id: str, active: bool) -> None:
        with self._db:
            self._db.execute(
                "UPDATE pool SET active=? WHERE rotation_id=? AND track_id=?",
                (1 if active else 0, rotation_id, track_id),
            )

    def add_event(
        self, rotation_id: str, track_id: str, event: str, actor: str, reason: str | None
    ) -> None:
        with self._db:
            self._db.execute(
                self._EVENT_INSERT, (rotation_id, track_id, event, _now(), actor, reason)
            )

    def missing_years(self, rotation_id: str, limit: int) -> list[Row]:
        """Pool rows whose release year was never looked up, oldest additions first."""
        rows = self._db.execute(
            "SELECT * FROM pool WHERE rotation_id=? AND release_year IS NULL "
            "ORDER BY added_on, track_id LIMIT ?",
            (rotation_id, limit),
        ).fetchall()
        return [self._pool_row(r) for r in rows]

    def new_songs_on(self, rotation_id: str, day: str) -> int:
        return self._db.execute(
            "SELECT COUNT(*) FROM pool WHERE rotation_id=? AND source='new' AND added_on=?",
            (rotation_id, day),
        ).fetchone()[0]

    def artists_at(self, rotation_id: str, position: int, before: str, limit: int) -> list[str]:
        """The primary artist at `position` in each of the last `limit` runs before `before`,
        newest first."""
        rows = self._db.execute(
            "SELECT p.primary_artist FROM daily_tracks t JOIN pool p"
            " ON p.rotation_id = t.rotation_id AND p.track_id = t.track_id"
            " WHERE t.rotation_id=? AND t.position=? AND t.run_date<?"
            " ORDER BY t.run_date DESC LIMIT ?",
            (rotation_id, position, before, limit),
        ).fetchall()
        return [r[0] for r in rows]

    def last_new_song_date(self, rotation_id: str) -> str | None:
        r = self._db.execute(
            "SELECT MAX(added_on) AS d FROM pool WHERE rotation_id=? AND source='new'",
            (rotation_id,),
        ).fetchone()
        return r["d"] if r else None

    # ---- runs ---------------------------------------------------------------

    def play_stats(self, rotation_id: str, before: str | None = None) -> dict[str, tuple[int, str]]:
        """track_id -> (appearances, last run date) over runs strictly before `before` (or all)."""
        sql = "SELECT track_id, COUNT(*) AS n, MAX(run_date) AS last FROM daily_tracks WHERE rotation_id=?"
        args: tuple[Any, ...] = (rotation_id,)
        if before:
            sql += " AND run_date<?"
            args += (before,)
        rows = self._db.execute(sql + " GROUP BY track_id", args).fetchall()
        return {r["track_id"]: (r["n"], r["last"]) for r in rows}

    @staticmethod
    def _run_row(r: sqlite3.Row) -> Row:
        d = dict(r)
        d["rule_report"] = json.loads(d["rule_report"])
        d["relaxations"] = json.loads(d["relaxations"])
        return d

    def run(self, rotation_id: str, run_date: str) -> Row | None:
        r = self._db.execute(
            "SELECT * FROM daily_runs WHERE rotation_id=? AND run_date=?", (rotation_id, run_date)
        ).fetchone()
        return self._run_row(r) if r else None

    def last_run(self, rotation_id: str) -> Row | None:
        r = self._db.execute(
            "SELECT * FROM daily_runs WHERE rotation_id=? ORDER BY run_date DESC LIMIT 1",
            (rotation_id,),
        ).fetchone()
        return self._run_row(r) if r else None

    def runs_since(self, rotation_id: str, since: str) -> list[Row]:
        rows = self._db.execute(
            "SELECT * FROM daily_runs WHERE rotation_id=? AND run_date>=? ORDER BY run_date DESC",
            (rotation_id, since),
        ).fetchall()
        return [self._run_row(r) for r in rows]

    def run_tracks(self, rotation_id: str, run_date: str) -> list[Row]:
        rows = self._db.execute(
            "SELECT d.position, d.track_id, d.movement, d.gap_at_pick, d.bucket, "
            "COALESCE(d.list_track_id, d.track_id) AS list_id, "
            "p.uri, p.title, p.primary_artist FROM daily_tracks d "
            "JOIN pool p ON p.rotation_id=d.rotation_id AND p.track_id=d.track_id "
            "WHERE d.rotation_id=? AND d.run_date=? ORDER BY d.position",
            (rotation_id, run_date),
        ).fetchall()
        return [dict(r) for r in rows]

    def record_run(
        self, rotation_id: str, run: Row, tracks: list[Row], replace: bool = False
    ) -> None:
        """Write the run and its tracks in one transaction; with replace, that date's previous
        records go in the same transaction, so history is never lost half-way."""
        with self._db:
            if replace:
                self._db.execute(
                    "DELETE FROM daily_tracks WHERE rotation_id=? AND run_date=?",
                    (rotation_id, run["run_date"]),
                )
                self._db.execute(
                    "DELETE FROM daily_runs WHERE rotation_id=? AND run_date=?",
                    (rotation_id, run["run_date"]),
                )
            self._db.execute(
                "INSERT INTO daily_runs (rotation_id, run_date, playlist_id, playlist_name, "
                "rule_report, relaxations, created_at) VALUES (?,?,?,?,?,?,?)",
                (
                    rotation_id,
                    run["run_date"],
                    run["playlist_id"],
                    run["playlist_name"],
                    json.dumps(run["rule_report"]),
                    json.dumps(run["relaxations"]),
                    _now(),
                ),
            )
            self._db.executemany(
                "INSERT INTO daily_tracks (rotation_id, run_date, position, track_id, movement, "
                "gap_at_pick, bucket) VALUES (?,?,?,?,?,?,?)",
                [
                    (
                        rotation_id,
                        run["run_date"],
                        t["position"],
                        t["track_id"],
                        t["movement"],
                        t.get("gap_at_pick"),
                        t["bucket"],
                    )
                    for t in tracks
                ],
            )

    def delete_run(self, rotation_id: str, run_date: str) -> None:
        with self._db:
            self._db.execute(
                "DELETE FROM daily_tracks WHERE rotation_id=? AND run_date=?",
                (rotation_id, run_date),
            )
            self._db.execute(
                "DELETE FROM daily_runs WHERE rotation_id=? AND run_date=?", (rotation_id, run_date)
            )

    def runs_beyond_retention(self, rotation_id: str, keep_from: str) -> list[Row]:
        """Runs dated before `keep_from` whose playlist is still on Spotify, never the newest run."""
        rows = self._db.execute(
            "SELECT * FROM daily_runs WHERE rotation_id=? AND playlist_removed_at IS NULL "
            "AND run_date<? AND run_date<(SELECT MAX(run_date) FROM daily_runs WHERE rotation_id=?) "
            "ORDER BY run_date",
            (rotation_id, keep_from, rotation_id),
        ).fetchall()
        return [self._run_row(r) for r in rows]

    def runs_beyond_count(self, rotation_id: str, keep: int) -> list[Row]:
        """Runs older than the newest `keep` (at least 1) whose playlist is still on Spotify."""
        rows = self._db.execute(
            "SELECT * FROM daily_runs WHERE rotation_id=? AND playlist_removed_at IS NULL "
            "AND run_date<(SELECT MIN(run_date) FROM (SELECT run_date FROM daily_runs "
            "WHERE rotation_id=? ORDER BY run_date DESC LIMIT ?)) ORDER BY run_date",
            (rotation_id, rotation_id, max(1, keep)),
        ).fetchall()
        return [self._run_row(r) for r in rows]

    def is_run_playlist(self, playlist_id: str) -> bool:
        """Whether a playlist is (or was) the dated list of any rotation's run."""
        r = self._db.execute(
            "SELECT 1 FROM daily_runs WHERE playlist_id=? LIMIT 1", (playlist_id,)
        ).fetchone()
        return r is not None

    def live_runs(self, rotation_id: str) -> list[Row]:
        """This rotation's runs whose playlist is still on Spotify, oldest first."""
        rows = self._db.execute(
            "SELECT * FROM daily_runs WHERE rotation_id=? AND playlist_removed_at IS NULL "
            "ORDER BY run_date",
            (rotation_id,),
        ).fetchall()
        return [self._run_row(r) for r in rows]

    def reactivated_since(self, rotation_id: str, track_id: str, since: str) -> bool:
        """Whether the track was switched back on at or after `since` (a UTC ISO timestamp, whole
        seconds: the same second counts as after)."""
        r = self._db.execute(
            "SELECT 1 FROM pool_events WHERE rotation_id=? AND track_id=? "
            "AND event='reactivated' AND at>=? LIMIT 1",
            (rotation_id, track_id, since),
        ).fetchone()
        return r is not None

    def live_list_tracks(self, other_than: str) -> list[Row]:
        """Every track on a dated list of another rotation whose playlist is still on Spotify, with
        list_id, the recording on that list."""
        rows = self._db.execute(
            "SELECT r.rotation_id, r.run_date, r.playlist_name, p.track_id, p.isrc, p.title_key, "
            "COALESCE(d.list_track_id, d.track_id) AS list_id FROM daily_runs r "
            "JOIN daily_tracks d ON d.rotation_id=r.rotation_id AND d.run_date=r.run_date "
            "JOIN pool p ON p.rotation_id=d.rotation_id AND p.track_id=d.track_id "
            "WHERE r.rotation_id<>? AND r.playlist_removed_at IS NULL "
            "ORDER BY r.rotation_id, r.run_date",
            (other_than,),
        ).fetchall()
        return [dict(r) for r in rows]

    def mark_playlist_removed(self, rotation_id: str, run_date: str) -> None:
        with self._db:
            self._db.execute(
                "UPDATE daily_runs SET playlist_removed_at=? WHERE rotation_id=? AND run_date=?",
                (_now(), rotation_id, run_date),
            )

    # ---- across rotations (global counts) ----------------------------------

    def all_pool_rows(self) -> list[Row]:
        """The identity of every pool row of every rotation."""
        rows = self._db.execute(
            "SELECT rotation_id, track_id, uri, isrc, title, artists, primary_artist, active "
            "FROM pool ORDER BY rotation_id, track_id"
        ).fetchall()
        return [self._pool_row(r) for r in rows]

    def plays_between(self, start: str, end: str) -> list[Row]:
        """One row per track on any rotation's dated list dated start..end (inclusive). Rows
        outlive retention, vetoes and quarantine; a forced run replaces its date's rows."""
        rows = self._db.execute(
            "SELECT rotation_id, run_date, track_id FROM daily_tracks "
            "WHERE run_date>=? AND run_date<=?",
            (start, end),
        ).fetchall()
        return [dict(r) for r in rows]

    def list_counted(self, playlist_id: str) -> Row | None:
        """A counted hand-built list: its name, date and track count, or None."""
        r = self._db.execute(
            "SELECT playlist_name, play_date, COUNT(*) AS tracks FROM list_plays "
            "WHERE playlist_id=? GROUP BY playlist_name, play_date",
            (playlist_id,),
        ).fetchone()
        return dict(r) if r else None

    def add_list_plays(
        self, playlist_id: str, playlist_name: str, play_date: str, tracks: list[Row]
    ) -> None:
        """Count a hand-built list as played on play_date, in one transaction."""
        now = _now()
        with self._db:
            self._db.executemany(
                "INSERT INTO list_plays (playlist_id, playlist_name, play_date, position, "
                "track_id, isrc, title, artists, counted_at) VALUES (?,?,?,?,?,?,?,?,?)",
                [
                    (
                        playlist_id,
                        playlist_name,
                        play_date,
                        pos,
                        t["track_id"],
                        t.get("isrc"),
                        t["title"],
                        json.dumps(t["artists"]),
                        now,
                    )
                    for pos, t in enumerate(tracks, 1)
                ],
            )

    def list_plays_between(self, start: str, end: str) -> list[Row]:
        rows = self._db.execute(
            "SELECT playlist_name, play_date, track_id, isrc, title, artists FROM list_plays "
            "WHERE play_date>=? AND play_date<=?",
            (start, end),
        ).fetchall()
        return [{**dict(r), "artists": json.loads(r["artists"])} for r in rows]

    def global_config(self) -> dict[str, Any]:
        """The stored server-wide settings (defaults.GLOBAL fills the rest)."""
        r = self._db.execute("SELECT value FROM meta WHERE key='global_config'").fetchone()
        return json.loads(r["value"]) if r else {}

    def put_global_config(self, config: dict[str, Any]) -> None:
        with self._db:
            self._db.execute(
                "INSERT INTO meta (key, value) VALUES ('global_config', ?) "
                "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                (json.dumps(config),),
            )

    # ---- library index ------------------------------------------------------

    def library_index_refreshed_at(self) -> str | None:
        r = self._db.execute(
            "SELECT value FROM meta WHERE key='library_index_refreshed_at'"
        ).fetchone()
        return r["value"] if r else None

    def replace_library_index(self, rows: list[Row]) -> None:
        with self._db:
            self._db.execute("DELETE FROM library_index")
            self._db.executemany(
                "INSERT OR IGNORE INTO library_index (playlist_id, playlist_name, track_id, isrc, "
                "norm_key) VALUES (?,?,?,?,?)",
                [
                    (
                        r["playlist_id"],
                        r["playlist_name"],
                        r["track_id"],
                        r.get("isrc"),
                        r["norm_key"],
                    )
                    for r in rows
                ],
            )
            self._db.execute(
                "INSERT INTO meta (key, value) VALUES ('library_index_refreshed_at', ?) "
                "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                (_now(),),
            )

    def library_matches(self, track_id: str, isrc: str | None, norm_key: str) -> list[Row]:
        """Owned playlists holding this song, each with how it matched (id, isrc, or title)."""
        rows = self._db.execute(
            "SELECT DISTINCT playlist_id, playlist_name, "
            "CASE WHEN track_id=? THEN 'id' WHEN isrc IS NOT NULL AND isrc=? THEN 'isrc' "
            "ELSE 'title' END AS matched FROM library_index "
            "WHERE track_id=? OR (isrc IS NOT NULL AND isrc=?) OR norm_key=? ORDER BY playlist_name",
            (track_id, isrc, track_id, isrc, norm_key),
        ).fetchall()
        return [dict(r) for r in rows]


# --------------------------------------------------------------------------- process-wide holder

_STORE: Store | None = None


def get_store() -> Store:
    """The process-wide store, opened lazily at ROTATION_DB (default data/rotation.db)."""
    global _STORE
    if _STORE is None:
        _STORE = Store(os.environ.get("ROTATION_DB", "").strip() or DEFAULT_PATH)
    return _STORE
