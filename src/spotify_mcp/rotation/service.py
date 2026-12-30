"""The rotation operations behind tools/rotation.py: one class, one method per tool.

Every Spotify call goes through SpotifyClient (so the regime stays invisible here), every read or
write of rotation state goes through Store, and the picking is engine.select(). "Today" is the
rotation's local date (Europe/Lisbon). Public methods sit behind the client's _api boundary (plus
sqlite errors) so nothing but a clean ToolError leaves a rotation tool, and the writing ones hold
a per-rotation lock so a scheduled run and a manual one cannot interleave."""

from __future__ import annotations

import asyncio
import datetime as dt
import functools
import logging
import random
import re
import sqlite3
from collections import Counter
from collections.abc import Callable, Sequence
from typing import Any
from zoneinfo import ZoneInfo

from fastmcp.exceptions import ToolError

from ..client import RateLimitedError, SpotifyClient, _api, get_client, parse_id
from . import defaults, engine, songs
from .songs import norm_key, same_song
from .store import Store, get_store

log = logging.getLogger("spotify_mcp")

Json = dict[str, Any]

ROMAN = ("I", "II", "III", "IV", "V", "VI", "VII", "VIII", "IX", "X")
PAGE = 50
DESCRIPTION_MAX = 300  # Spotify's playlist description limit
NEW_SRC_POSITION = 99  # new songs sort after the seeded ones inside their movement
BUCKET_LABEL = {"C6": "C", "C7": "C"}  # stored vocabulary: A, B, C, F, debut
# Caps on model-supplied values: a runaway or poisoned value must not persist unbounded, and the
# actor name is logged, so it is kept to a plain token.
ACTOR_RE = re.compile(r"^[a-z0-9_-]{1,32}$")
NOTE_MAX = 300
TASTE_BRIEF_MAX = 4000
NAME_TEMPLATE_MAX = 100
LIBRARY_CHECK_MAX = 25
HISTORY_DAYS_MAX = 365
TRACK_COUNT_MAX = 100  # one add-items call
PERIOD_DAYS_MAX = 31
GAP_PERIODS_MAX = 52  # exclude_periods and rested_periods
RETENTION_DAYS_MAX = 366
RETENTION_LISTS_MAX = 60
COUNT_DAYS = 30  # the global count: plays across rotations in this many days
GLOBAL_REST_MAX = 60
COUNTS_DAYS_MAX = 366
COUNTS_LIMIT_MAX = 1000
LIST_TRACKS_MAX = 200  # tracks of one counted hand-built list
NEW_SONG_EVERY_DAYS_MAX = 366
POOL_FLOOR_MAX = 5000
NEW_SONGS_MAX = 10
ROTATION_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,31}$")
LANG_RE = re.compile(r"^[a-z]{2}$")  # ISO 639-1
ORDER_MODES = ("shuffle", "source")
OPENER_RUNS = 7  # the opener avoids the artists that opened this many runs before
ENRICH_MAX = 50
# Between two lookups of one pass: 50 take about 20 s. On 2026-11-30 four passes of 100 at once
# made Spotify block single-track lookups until the next morning.
ENRICH_PAUSE_S = 0.4
RETRY_AFTER_MAX_S = 7 * 86400  # a Retry-After beyond this, or not a number, reads as this
FIND_MAX = 50  # queries per find_tracks call
FIND_CONCURRENCY = 4  # searches in flight at once, gentle on Spotify's rate limit
FIND_TEXT_MAX = 200
MARKET_RE = re.compile(r"^[A-Z]{2}$")
ECHO_MAX = 100  # caller strings echoed back in a result or an error are cut to this
QUARANTINE_SHARE_MAX = 4  # more than 1/4 of a list missing at once: report, quarantine nothing
YEAR_MIN, YEAR_MAX = 1900, 2100
DATE_TOKENS = re.compile(
    r"\{(date|dd|mm|yy|yyyy)(?::([^{}]+))?\}"
)  # {date}, {dd}.{mm}., {date:%d.%m.}
TOKEN_FORMAT = {"dd": "%d", "mm": "%m", "yy": "%y", "yyyy": "%Y"}


def is_int(value: Any) -> bool:
    """A real integer: bool is an int in Python, but never a valid count or number here."""
    return isinstance(value, int) and not isinstance(value, bool)


def plain_text(text: str, limit: int) -> str:
    """Text from Spotify as one plain line: every control character and every run of whitespace
    becomes one space, cut to `limit`."""
    return " ".join("".join(c if c.isprintable() else " " for c in text).split())[:limit]


def release_year(release_date: str | None) -> int:
    """The year of an album release date ('1985-07-16', '1985-07' or '1985'); 0 when unknown."""
    head = (release_date or "")[:4]
    return int(head) if head.isdigit() else 0


def recording_fields(track: Json, artists: list[str], key: str) -> Json:
    """The pool columns that describe a recording, from a Spotify track, its artists and norm_key."""
    return {
        "track_id": track["id"],
        "uri": track["uri"],
        "title": track["name"],
        "artists": artists,
        "primary_artist": artists[0],
        "isrc": track.get("isrc"),
        "duration_ms": track.get("duration_ms"),
        "title_key": key,
        "release_year": release_year(track.get("release_date")),
    }


def skipped_movements(cfg: Json, day: dt.date | None) -> list[int]:
    """The movements this day's list leaves out: weekend_skip_movements on a Saturday or Sunday."""
    if day is None or day.weekday() < 5 or cfg["movements"] <= 1:
        return []
    return sorted(set(cfg.get("weekend_skip_movements") or []))


def engine_config(cfg: Json, day: dt.date | None = None) -> dict[str, Any]:
    """Percent rules -> counts for the engine. Caps round down, minimums round up. On a day that
    skips movements, the list keeps its length over the movements left (24 over 3 -> 8 each)."""
    n = cfg["track_count"]
    single = cfg["movements"] <= 1
    skip = skipped_movements(cfg, day)
    extra: dict[str, Any] = {}
    if skip:
        moves = [m for m in range(1, cfg["movements"] + 1) if m not in skip]
        extra = {"movement_ids": moves, "per_movement": n // len(moves)}
    return {
        "size": n,
        "movements": 1 if single else cfg["movements"],
        "per_movement": n if single else cfg["per_movement"],
        "period_days": cfg["period_days"],
        "exclude_periods": cfg["exclude_periods"],
        "rested_periods": cfg["rested_periods"],
        "cap_3_4": cfg["cap_3_4_pct"] * n // 100,
        "cap_3_5": cfg["cap_3_5_pct"] * n // 100,
        "min_fresh": -(-cfg["min_fresh_pct"] * n // 100),
        "artist_cap": cfg["artist_cap"],
        "lookahead_margin": cfg["lookahead_margin"],
        "vintage_before": cfg["vintage_before"],
        "vintage_max": cfg["vintage_max"],
        "lang_max": {k: v * n // 100 for k, v in (cfg["lang_max_pct"] or {}).items()},
        **extra,
    }


def opener_position(cfg: Json) -> int:
    """The first slot no position rule holds: where the list opens, for the opener's variety. A
    one-run pin there leaves it where it is: that day's pinned artist counts as the opener."""
    taken = {r["position"] for r in cfg.get("position_rules") or []}
    return next(p for p in range(1, cfg["track_count"] + 2) if p not in taken)


def movement_for(position: int, length: int, movements: int) -> int:
    """Spread a playlist of `length` tracks evenly over the movements (the first ones take the
    remainder): 24 -> 6/6/6/6, 23 -> 6/6/6/5, 69 -> 18/17/17/17. One movement -> always 1."""
    if movements <= 1:
        return 1
    base, extra = divmod(length, movements)
    bound = 0
    for m in range(1, movements + 1):
        bound += base + (1 if m <= extra else 0)
        if position <= bound:
            return m
    return movements


def _boundary(fn):
    """The client's _api boundary plus sqlite errors: only ToolError leaves a rotation tool."""
    inner = _api(fn)

    @functools.wraps(fn)
    async def wrapper(*args: Any, **kwargs: Any) -> Any:
        try:
            return await inner(*args, **kwargs)
        except sqlite3.Error as exc:
            raise ToolError(f"rotation store error: {exc}") from None

    return wrapper


class RotationService:
    def __init__(
        self,
        store: Store,
        client: SpotifyClient,
        now: Callable[[dt.tzinfo], dt.datetime] | None = None,
    ):
        self._store = store
        self._client = client
        self._now = now or dt.datetime.now  # injectable clock, for tests
        self._locks: dict[str, asyncio.Lock] = {}
        # One generate at a time across rotations: a run then always sees every other rotation's
        # finished list, which exclusivity depends on.
        self._generate_lock = asyncio.Lock()
        # One enrich pass at a time across rotations, since each lookup is a Spotify call.
        self._enrich_lock = asyncio.Lock()

    # ---- helpers ------------------------------------------------------------

    def _lock(self, rotation: str) -> asyncio.Lock:
        return self._locks.setdefault(rotation, asyncio.Lock())

    def _cfg(self, rotation: str) -> Json:
        stored = self._store.get_config(rotation)
        if stored is None:
            raise ToolError(f"rotation {rotation!r} is not set up yet: run rotation_seed first.")
        return {**defaults.BASE, **stored}

    def _today(self, cfg: Json) -> dt.date:
        return self._now(ZoneInfo(cfg["timezone"])).date()

    def _date(self, cfg: Json, date: str | None) -> dt.date:
        if not date:
            return self._today(cfg)
        try:
            return dt.date.fromisoformat(date)
        except ValueError:
            raise ToolError(f"date must be YYYY-MM-DD, got {date!r}") from None

    @staticmethod
    def _actor(actor: str) -> str:
        if not ACTOR_RE.match(actor or ""):
            raise ToolError("actor must be 1-32 characters of a-z, 0-9, '-' or '_'")
        return actor

    @staticmethod
    def _lang(value: str | None) -> str | None:
        """An ISO 639-1 code ('en', 'fr'), lowercased; '' or None means unknown."""
        v = (value or "").strip().lower()
        if v and not LANG_RE.match(v):
            raise ToolError(f"lang must be a two-letter ISO 639-1 code such as 'en', got {value!r}")
        return v or None

    @staticmethod
    def _text(value: str | None, what: str, limit: int) -> str:
        value = (value or "").strip()
        if len(value) > limit:
            raise ToolError(f"{what} must be at most {limit} characters")
        return value

    @staticmethod
    def _name(cfg: Json, day: dt.date) -> str:
        """Render name_template: {date} is the ISO date, {dd} {mm} {yy} {yyyy} its parts, and
        {date:%d.%m.} any strftime pattern. Plain substitution, never str.format: the template is
        editable from chat."""

        def render(m: re.Match[str]) -> str:
            token, fmt = m.group(1), m.group(2)
            if token == "date":
                return day.strftime(fmt) if fmt else day.isoformat()
            return day.strftime(TOKEN_FORMAT[token])

        return DATE_TOKENS.sub(render, cfg["name_template"])

    def _validate_name_template(self, value: Any) -> str:
        t = self._text(str(value), "name_template", NAME_TEMPLATE_MAX)
        if not DATE_TOKENS.search(t) or not DATE_TOKENS.sub("", t).strip():
            raise ToolError(
                "name_template needs a date token ({date}, {dd}, {mm}, {yyyy} or "
                "{date:<strftime>}) plus a fixed name"
            )
        try:
            rendered = self._name({"name_template": t}, dt.date(2026, 1, 31))
        except ValueError as exc:
            raise ToolError(f"name_template date format is invalid: {exc}") from None
        if rendered == DATE_TOKENS.sub("", t):
            raise ToolError("name_template date format renders nothing")
        return t

    @staticmethod
    def _position(value: Any, size: int) -> int:
        """A 1-based slot from a number, a digit string, 'first' or 'last'."""
        pos = value
        if isinstance(pos, str):
            pos = {"first": 1, "last": size}.get(pos.strip().lower(), pos)
            if isinstance(pos, str) and pos.strip().isdigit():
                pos = int(pos)
        if not is_int(pos) or not 1 <= pos <= size:
            raise ToolError(f"position must be 1-{size}, 'first' or 'last', got {value!r}")
        return pos

    def _validate_position_rules(self, cfg: Json, rotation: str, value: Any) -> list[Json]:
        if not isinstance(value, list):
            raise ToolError(
                "position_rules must be a list of {position, artist} objects; [] clears"
            )
        pool_artists = {
            r["primary_artist"].casefold(): r["primary_artist"] for r in self._store.pool(rotation)
        }
        size, n_moves = cfg["track_count"], cfg["movements"]
        out: list[Json] = []
        seen: set[int] = set()
        for rule in value:
            if not isinstance(rule, dict) or "position" not in rule or "artist" not in rule:
                raise ToolError(
                    "each position rule needs position (1-based, 'first' or 'last') and artist"
                )
            pos = self._position(rule["position"], size)
            if pos in seen:
                raise ToolError(f"position {pos} is given twice")
            seen.add(pos)
            artist = str(rule["artist"]).strip()
            if artist.casefold() not in pool_artists:
                raise ToolError(
                    f"no pool track by {artist!r}; the artist must already be in the pool"
                )
            entry: Json = {"position": pos, "artist": pool_artists[artist.casefold()]}
            moves = rule.get("movements")
            if moves is not None:
                good = (
                    isinstance(moves, list)
                    and moves
                    and all(is_int(x) and 1 <= x <= n_moves for x in moves)
                )
                if not good:
                    raise ToolError(f"movements must be a non-empty list of numbers 1-{n_moves}")
                entry["movements"] = sorted(set(moves))
            out.append(entry)
        return sorted(out, key=lambda r: r["position"])

    @staticmethod
    def _validate_weekend(cfg: Json) -> list[int]:
        value = cfg.get("weekend_skip_movements")
        if not isinstance(value, list) or not all(is_int(m) for m in value):
            raise ToolError("weekend_skip_movements must be a list of movement numbers; [] clears")
        skip = sorted(set(value))
        if not skip:
            return []
        n_moves, size = cfg["movements"], cfg["track_count"]
        if n_moves <= 1 or not all(1 <= m <= n_moves for m in skip):
            raise ToolError(
                f"weekend_skip_movements must name movements 1-{n_moves} (of more than 1)"
            )
        left = n_moves - len(skip)
        if left < 1 or size % left:
            raise ToolError(
                f"after skipping {skip}, {left} movement(s) must share the {size} tracks evenly"
            )
        return skip

    @staticmethod
    def _marker(d: str) -> str:
        """The start of every description this service writes; identifies our playlists."""
        return f"{d} | R2 "

    def _pool_view(self, rotation: str, before: str | None, active_only: bool) -> list[Json]:
        """Pool rows plus play_count / last_played derived from the runs before `before`."""
        stats = self._store.play_stats(rotation, before)
        out = []
        for row in self._store.pool(rotation, active_only=active_only):
            n, last = stats.get(row["track_id"], (0, None))
            row["play_count"] = row["count_offset"] + n
            row["last_played"] = last
            out.append(row)
        return out

    @staticmethod
    def _engine_track(row: Json, movements: int) -> engine.Track:
        last = row["last_played"]
        return {
            "id": row["track_id"],
            "artist": row["primary_artist"],
            "move": 1 if movements <= 1 else min(row["movement"], movements),
            "src_pos": row["src_position"],
            "count": row["play_count"],
            "last": dt.date.fromisoformat(last) if last else None,
            "active": row["active"],
            "year": row.get("release_year") or None,
            "lang": row.get("lang"),
        }

    async def _all_playlist_items(self, playlist_id: str) -> list[Json]:
        items: list[Json] = []
        offset = 0
        while True:
            page = await self._client.playlist_items(playlist_id, limit=PAGE, offset=offset)
            items.extend(page)
            if len(page) < PAGE:
                return items
            offset += PAGE

    async def _owned_playlists(self) -> list[Json]:
        me = (await self._client.me())["id"]
        out: list[Json] = []
        offset = 0
        while True:
            page = await self._client.my_playlists(limit=PAGE, offset=offset)
            if page and all(p.get("owner_id") is None for p in page):
                # Never fail open: without owner ids every playlist would look like someone else's.
                raise ToolError("Spotify returned playlists without owner ids; cannot tell yours")
            out.extend(p for p in page if p and p.get("owner_id") == me)
            if len(page) < PAGE:
                return out
            offset += PAGE

    async def _owned_playlist(self, value: Any, what: str) -> tuple[str, Json] | None:
        """(id, playlist) for a playlist you own; '' gives None; anything else is refused."""
        if not str(value).strip():
            return None
        pid = parse_id(str(value))
        pl = await self._client.get_playlist(pid)
        if not pl or pl.get("owner_id") != (await self._client.me())["id"]:
            raise ToolError(f"{what} must be a playlist you own")
        return pid, pl

    async def _owned_playlist_id(self, value: Any, what: str) -> str | None:
        """A playlist id for the config: '' clears it; anything else must be a playlist you own."""
        found = await self._owned_playlist(value, what)
        return found[0] if found else None

    async def _removed_by_user(
        self, rotation: str, active: dict[str, Json]
    ) -> tuple[list[Json], list[str]]:
        """Active pool tracks missing from a dated list of this rotation still on Spotify: removed
        in the app. Fails closed: a list is only checked when the items read add up to the total
        Spotify reports and none is unavailable (no id), and when more than a quarter of its
        recorded tracks look removed at once (a partial read, or a refill the store never
        recorded), nothing is taken out and a note says so. A track switched back on after a list
        was made is never taken out again for that list. A song whose recording was replaced
        since counts as present in either recording."""
        found: dict[str, Json] = {}
        notes: list[str] = []
        for run in self._store.live_runs(rotation):
            name = run["playlist_name"]
            try:
                total = ((await self._client.get_playlist(run["playlist_id"])) or {}).get("tracks")
                items = await self._all_playlist_items(run["playlist_id"])
            except ToolError as exc:
                notes.append(f"{name}: not read ({exc})")
                continue
            ids = [(i.get("item") or {}).get("id") for i in items]
            if total is None or len(ids) != total:
                notes.append(f"{name}: read {len(ids)} of {total} items, not checked")
                continue
            if None in ids:
                notes.append(f"{name}: holds unavailable items, not checked")
                continue
            present = set(ids)
            recorded = self._store.run_tracks(rotation, run["run_date"])
            missing = [
                t for t in recorded if t["list_id"] not in present and t["track_id"] not in present
            ]
            if len(missing) * QUARANTINE_SHARE_MAX > len(recorded):
                notes.append(
                    f"{name}: {len(missing)} of {len(recorded)} songs missing, more than a quarter "
                    "at once, so none was quarantined: check the list"
                )
                continue
            for t in missing:
                tid = t["track_id"]
                if tid not in active or tid in found:
                    continue
                if self._store.reactivated_since(rotation, tid, run["created_at"]):
                    continue
                found[tid] = {"run_date": run["run_date"], "playlist_name": name}
        return [{"track_id": k, **v} for k, v in found.items()], notes

    async def _quarantine(
        self, rotation: str, cfg: Json, removed: list[Json], by_id: dict[str, Json]
    ) -> Json:
        """Switch removed tracks off in the pool and add them to the quarantine playlist. The store
        comes first; a Spotify failure is reported, never undoes it, and never fails the run."""
        done: list[Json] = []
        for q in removed:
            row = by_id[q["track_id"]]
            self._store.set_active(rotation, q["track_id"], False)
            self._store.add_event(
                rotation,
                q["track_id"],
                "quarantined",
                "rotation",
                f"removed from {q['playlist_name']}"[:NOTE_MAX],
            )
            done.append(
                {
                    "uri": row["uri"],
                    "title": row["title"],
                    "artist": row["primary_artist"],
                    "from": q["playlist_name"],
                }
            )
            log.info(
                "rotation %s: quarantined %s - %s", rotation, row["primary_artist"], row["title"]
            )
        errors: list[str] = []
        qpid = cfg["quarantine_playlist_id"]
        try:
            items = await self._all_playlist_items(qpid)
            have = {(i.get("item") or {}).get("id") for i in items}
            add = [by_id[q["track_id"]]["uri"] for q in removed if q["track_id"] not in have]
            if add:
                await self._client.add_playlist_items(qpid, add)
        except ToolError as exc:
            errors.append(f"quarantine playlist: {exc}")
        err = await self._sync_pool_playlist(cfg, remove=[d["uri"] for d in done])
        if err:
            errors.append(err)
        return {"tracks": done, "errors": errors}

    async def _unfollow_quietly(self, playlist_id: str, why: str) -> str | None:
        """Best-effort unfollow: returns the error text instead of raising, so a stale or missing
        playlist never fails the day's run."""
        try:
            await self._client.unfollow_playlist(playlist_id)
        except ToolError as exc:
            log.warning("rotation: could not unfollow %s (%s): %s", playlist_id, why, exc)
            return str(exc)
        return None

    async def _ensure_library_index(self, cfg: Json, refresh: bool) -> str:
        """Rebuild the owned-playlists index when asked or when older than the TTL."""
        at = self._store.library_index_refreshed_at()
        if at and not refresh:
            age = dt.datetime.now(dt.UTC) - dt.datetime.fromisoformat(at)
            if age < dt.timedelta(hours=cfg["library_index_ttl_hours"]):
                return at
        rows = []
        for pl in await self._owned_playlists():
            for item in await self._all_playlist_items(pl["id"]):
                t = item.get("item") or {}
                if not t.get("id") or not t.get("artists"):
                    continue
                rows.append(
                    {
                        "playlist_id": pl["id"],
                        "playlist_name": pl["name"],
                        "track_id": t["id"],
                        "isrc": t.get("isrc"),
                        "norm_key": norm_key(t["name"], t["artists"][0]),
                    }
                )
        self._store.replace_library_index(rows)
        log.info("rotation: library index rebuilt, %d tracks", len(rows))
        return self._store.library_index_refreshed_at() or ""

    def _live_index(self, rotation: str) -> dict[str, list[Json]]:
        """The songs on other rotations' dated lists still on Spotify, keyed by id, ISRC and
        normalized title + artist, each with the lists it is on."""
        idx: dict[str, list[Json]] = {}
        for r in self._store.live_list_tracks(rotation):
            where = {
                "rotation": r["rotation_id"],
                "date": r["run_date"],
                "playlist_name": r["playlist_name"],
            }
            keys = self._live_keys(r["track_id"], r["isrc"], r["title_key"])
            if r["list_id"] != r["track_id"]:  # the list holds a recording replaced since
                keys.append(f"id:{r['list_id']}")
            for k in keys:
                if where not in idx.setdefault(k, []):
                    idx[k].append(where)
        return idx

    @staticmethod
    def _live_keys(track_id: str, isrc: str | None, key: str) -> list[str]:
        return [f"id:{track_id}", f"key:{key}"] + ([f"isrc:{isrc}"] if isrc else [])

    def _live_hits(
        self, idx: dict[str, list[Json]], track_id: str, isrc: str | None, key: str
    ) -> list[Json]:
        out: list[Json] = []
        for k in self._live_keys(track_id, isrc, key):
            out.extend(w for w in idx.get(k, []) if w not in out)
        return out

    def _check_track(
        self, rotation: str, track: Json, live: dict[str, list[Json]] | None = None
    ) -> Json:
        artists = track.get("artists") or ["Unknown"]
        key = norm_key(track["name"], artists[0])
        hit = self._store.pool_match(rotation, track["id"], track.get("isrc"), key)
        live = self._live_index(rotation) if live is None else live
        return {
            "uri": track.get("uri"),
            "title": track.get("name"),
            "artist": artists[0],
            "in_pool": hit is not None,
            "pool_match": (
                {
                    "title": hit["title"],
                    "artist": hit["primary_artist"],
                    "source": hit["source"],
                    "active": hit["active"],
                }
                if hit
                else None
            ),
            "playlists": self._store.library_matches(track["id"], track.get("isrc"), key),
            "on_live_lists": self._live_hits(live, track["id"], track.get("isrc"), key),
        }

    @staticmethod
    def _new_songs_due(
        cfg: Json, day: dt.date, active: int, last_new: str | None, added_today: int
    ) -> tuple[int, str]:
        """How many new songs are still due today (new_songs_per_run on a due day), and why."""
        per_run = cfg["new_songs_per_run"]
        if added_today >= per_run:
            return 0, f"{added_today} new song(s) already added today"
        if added_today:
            return per_run - added_today, f"{added_today} of {per_run} new songs added today"
        last = dt.date.fromisoformat(last_new) if last_new else None
        if active < cfg["pool_floor"]:
            return per_run, f"active pool {active} is below the floor of {cfg['pool_floor']}"
        if day <= dt.date.fromisoformat(cfg["new_song_daily_until"]):
            return per_run, f"new songs every day until {cfg['new_song_daily_until']}"
        every = cfg["new_song_then_every_days"]
        since = (day - last).days if last else None
        if since is None:
            return per_run, "no new song yet"
        if since >= every - 1:  # the window is `every` days including the day it was added
            return per_run, f"{since} days since the last new song; they are due every {every} days"
        return 0, f"next new songs due in {every - 1 - since} days"

    async def _sync_pool_playlist(
        self, cfg: Json, add: Sequence[str] = (), remove: Sequence[str] = ()
    ) -> str | None:
        """Keep the pool playlist in step with the active pool: remove first, then add, so a uri
        is never listed twice. Best effort: the error text, or None (also when none is set)."""
        pid = cfg.get("pool_playlist_id")
        if not pid or not (add or remove):
            return None
        try:
            gone = [*remove, *add]  # adding re-adds once, wherever it was
            await self._client.remove_playlist_items(pid, gone)
            if add:
                await self._client.add_playlist_items(pid, list(add))
        except ToolError as exc:
            log.warning("rotation: pool playlist %s not updated: %s", pid, exc)
            return f"pool playlist: {exc}"
        return None

    # ---- across rotations ---------------------------------------------------

    def _global_cfg(self) -> Json:
        return {**defaults.GLOBAL, **self._store.global_config()}

    def _global_today(self) -> dt.date:
        """Today for the server-wide tools: list dates count in the rotations' time zone."""
        return self._now(ZoneInfo(defaults.BASE["timezone"])).date()

    def _ledger(self, day: dt.date, days: int, probes: Sequence[Json] = ()) -> songs.Ledger:
        """Every pool's songs with their plays in the `days` days that end with `day`: the
        rotations' dated lists and the counted hand-built lists. probes: tracks to look up."""
        start, end = self._since(day, days), day.isoformat()
        return songs.Ledger(
            self._store.all_pool_rows(),
            self._store.plays_between(start, end),
            self._store.list_plays_between(start, end),
            probes,
        )

    @staticmethod
    def _since(day: dt.date, days: int) -> str:
        """The first date of the `days` days that end with `day`."""
        return (day - dt.timedelta(days=days - 1)).isoformat()

    @staticmethod
    def _probe(track: Json) -> Json:
        """A Spotify track as a song entry, for a ledger lookup."""
        return {
            "track_id": track.get("id"),
            "isrc": track.get("isrc"),
            "title": track.get("name") or "",
            "artists": track.get("artists") or [],
        }

    def _global_rest(
        self,
        ledger: songs.Ledger,
        rotation: str,
        day: dt.date,
        pool: list[Json],
        held: dict[str, str],
        pinned: set[str],
        rest_days: int,
    ) -> Json:
        """Hold back each shared song of this pool that a dated list of any rotation, this one
        included, held in the last rest_days days or today. This run's own date does not count,
        so a forced run never holds back its own list. A pin plays anyway and is reported."""
        since, d = self._since(day, rest_days + 1), day.isoformat()
        n, pinned_in_rest = 0, []
        for r in pool:
            tid = r["track_id"]
            song = ledger.group(rotation, tid)
            if tid in held or not ledger.shared(song):
                continue
            last = ledger.plays(song, since, d, skip=(rotation, d))
            if not last:
                continue
            if tid in pinned:
                pinned_in_rest.append(r["title"])
                continue
            # Never "on the ...": the scheduled tasks print every reason that starts so.
            held[tid] = f"global rest: {last[0][1]} {last[0][0]}"[:NOTE_MAX]
            n += 1
        out: Json = {"days": rest_days, "held": n}
        if pinned_in_rest:
            out["pinned"] = pinned_in_rest
        return out

    def _description(self, report: Json, new_today: list[Json]) -> str:
        r2, r3, r4 = report["R2_gap_3_4"], report["R3_gap_3_5"], report["R4_rested"]
        parts = [
            self._marker(report["date"]) + f"{r2['value']}/{r2['max']}",
            f"R3 {r3['value']}/{r3['max']}",
            f"R4 {r4['value']}>={r4['min']}",
            f"spread {report['R6_count_spread']}",
        ]
        if report["relaxations"]:
            parts.append("relaxed: " + "; ".join(report["relaxations"]))
        parts.extend(f"New today: {t['artist']} - {t['title']}" for t in new_today)
        return " | ".join(parts)[:DESCRIPTION_MAX]

    def _run_result(self, rotation: str, run: Json) -> Json:
        pid = run["playlist_id"]
        return {
            "rotation": rotation,
            "date": run["run_date"],
            "dry_run": False,
            "existing": True,
            "note": "a run for this date already exists; pass force=true to replace it",
            "playlist_id": pid,
            "playlist_url": f"https://open.spotify.com/playlist/{pid}",
            "playlist_name": run["playlist_name"],
            "tracks": [
                {
                    "position": t["position"],
                    "uri": t["uri"],
                    "title": t["title"],
                    "artist": t["primary_artist"],
                    "movement": t["movement"],
                    "bucket": t["bucket"],
                    "gap": t["gap_at_pick"],
                }
                for t in self._store.run_tracks(rotation, run["run_date"])
            ],
            "rule_report": run["rule_report"],
            "relaxations": run["relaxations"],
        }

    async def _apply_retention(self, rotation: str, cfg: Json, today: dt.date) -> Json:
        """Unfollow the dated playlists beyond retention: all but the newest retention_lists runs
        when that is set, else those older than retention_days (the newest run is always kept)."""
        if cfg["retention_lists"]:
            beyond = self._store.runs_beyond_count(rotation, cfg["retention_lists"])
        else:
            keep_from = (today - dt.timedelta(days=max(1, cfg["retention_days"]) - 1)).isoformat()
            beyond = self._store.runs_beyond_retention(rotation, keep_from)
        removed, errors = [], []
        for run in beyond:
            err = await self._unfollow_quietly(run["playlist_id"], f"retention {run['run_date']}")
            if err and "404" not in err:  # already gone counts as removed
                errors.append({"date": run["run_date"], "error": err})
                continue
            self._store.mark_playlist_removed(rotation, run["run_date"])
            removed.append(run["playlist_name"])
        return {"removed": removed, "errors": errors}

    @_boundary
    async def status(self, rotation: str, date: str | None = None) -> Json:
        cfg = self._cfg(rotation)
        day = self._date(cfg, date)
        pool = self._pool_view(rotation, before=None, active_only=False)
        active = [r for r in pool if r["active"]]
        counts = [r["play_count"] for r in active]
        last_run = self._store.last_run(rotation)
        last_new = self._store.last_new_song_date(rotation)
        due, why = self._new_songs_due(
            cfg, day, len(active), last_new, self._store.new_songs_on(rotation, day.isoformat())
        )
        per_artist = Counter(r["primary_artist"] for r in active)
        cap = cfg["max_pool_tracks_per_artist"]
        rest_days = self._global_cfg()["global_rest_days"]
        ledger = self._ledger(day, rest_days + 1)
        shared = [r for r in active if ledger.shared(ledger.group(rotation, r["track_id"]))]
        since, d = self._since(day, rest_days + 1), day.isoformat()
        resting = sum(
            1
            for r in shared
            if rest_days
            and ledger.plays(ledger.group(rotation, r["track_id"]), since, d, (rotation, d))
        )
        return {
            "global": {"rest_days": rest_days, "shared_songs": len(shared), "resting": resting},
            "rotation": rotation,
            "date": day.isoformat(),
            "pool": {"active": len(active), "inactive": len(pool) - len(active)},
            "pool_floor": cfg["pool_floor"],
            "last_run_date": last_run["run_date"] if last_run else None,
            "run_exists_today": self._store.run(rotation, day.isoformat()) is not None,
            "new_song_due": due > 0,
            "new_songs_due": due,
            "new_song_reason": why,
            "days_since_last_new": (day - dt.date.fromisoformat(last_new)).days
            if last_new
            else None,
            "play_count": {
                "min": min(counts, default=0),
                "max": max(counts, default=0),
                "spread": max(counts, default=0) - min(counts, default=0),
            },
            "artists_at_cap": sorted(a for a, n in per_artist.items() if n >= cap),
            "languages": dict(Counter(r["lang"] or "?" for r in active).most_common()),
            "release_years_missing": sum(1 for r in active if r["release_year"] is None),
            "tracks_per_artist": dict(per_artist.most_common()),
            "last_relaxations": last_run["relaxations"] if last_run else [],
            "taste_brief": cfg["taste_brief"],
        }

    @_boundary
    async def library_check(
        self, uris: list[str], rotation: str = "candlelight", refresh: bool = False
    ) -> Json:
        cfg = self._cfg(rotation)
        if not uris:
            raise ToolError("pass at least one track uri")
        if len(uris) > LIBRARY_CHECK_MAX:
            raise ToolError(f"at most {LIBRARY_CHECK_MAX} uris per call")
        refreshed = await self._ensure_library_index(cfg, refresh)
        live = self._live_index(rotation)
        checked = []
        for uri in uris:
            track = await self._client.get_item("track", uri, market=cfg["market"])
            if not track:
                raise ToolError(f"track not found: {uri}")
            checked.append(self._check_track(rotation, track, live))
        return {"tracks": checked, "index_refreshed_at": refreshed}

    @staticmethod
    def _found(t: Json) -> Json:
        return {
            "uri": t.get("uri"),
            "title": t.get("name"),
            "artists": t.get("artists"),
            "album": t.get("album"),
            "release_date": t.get("release_date"),
            "duration_ms": t.get("duration_ms"),
            **({"is_playable": t["is_playable"]} if "is_playable" in t else {}),
        }

    @_boundary
    async def find_tracks(
        self, queries: list[Any], rotation: str | None = None, market: str | None = None
    ) -> Json:
        """Search many songs at once. Each query is {title, artist}; a match has the same
        normalized title and one of its artists the same normalized name (remaster and feat.
        suffixes ignored), first in Spotify's order. The other exact matches come back as
        alternatives (album version vs. compilation); with no exact match, the top results come
        back as candidates. With a rotation, each match also says whether it is in the pool, on
        your playlists, or on another rotation's live list."""
        if not queries or len(queries) > FIND_MAX:
            raise ToolError(f"pass 1-{FIND_MAX} queries")
        wanted = []
        for q in queries:
            if not isinstance(q, dict) or not q.get("title") or not q.get("artist"):
                raise ToolError("each query needs title and artist")
            # quotes and backslashes are search syntax: a title may not reshape the query
            title = self._text(re.sub(r'["\\]', " ", str(q["title"])), "title", FIND_TEXT_MAX)
            artist = self._text(re.sub(r'["\\]', " ", str(q["artist"])), "artist", FIND_TEXT_MAX)
            wanted.append((title, artist))
        if market and not MARKET_RE.match(market):
            raise ToolError("market must be a two-letter country code such as 'PT'")
        cfg = self._cfg(rotation) if rotation else None
        market = market or (cfg["market"] if cfg else None)
        gate = asyncio.Semaphore(FIND_CONCURRENCY)

        async def one(title: str, artist: str) -> list[Json]:
            async with gate:
                found = await self._client.search(
                    f'track:"{title}" artist:"{artist}"', ["track"], limit=10, market=market
                )
            return [t for t in found.get("tracks", []) if t and t.get("uri")]

        results = await asyncio.gather(*(one(t, a) for t, a in wanted))
        live = None
        if cfg is not None:
            await self._ensure_library_index(cfg, refresh=False)
            live = self._live_index(rotation)
        exacts = [
            [
                t
                for t in tracks
                if any(
                    norm_key(t.get("name") or "", a) == norm_key(title, artist)
                    for a in t.get("artists") or []
                )
            ]
            for (title, artist), tracks in zip(wanted, results, strict=True)
        ]
        found_at = [i for i, e in enumerate(exacts) if e]
        day = self._today(cfg) if cfg else self._global_today()
        ledger = self._ledger(day, COUNT_DAYS, [self._probe(exacts[i][0]) for i in found_at])
        probe_of = {i: n for n, i in enumerate(found_at)}
        month, d = self._since(day, COUNT_DAYS), day.isoformat()
        out = []
        for i, ((title, artist), tracks) in enumerate(zip(wanted, results, strict=True)):
            exact = exacts[i]
            row: Json = {"query": {"title": title, "artist": artist}}
            if exact:
                row["match"] = self._found(exact[0])
                row["alternatives"] = [self._found(t) for t in exact[1:4]]
                if cfg is not None:
                    chk = self._check_track(rotation, exact[0], live)
                    row["match"].update(
                        in_pool=chk["in_pool"],
                        playlists=chk["playlists"],
                        on_live_lists=chk["on_live_lists"],
                    )
                song = ledger.probe(probe_of[i])  # informs only, refuses nothing
                row["match"]["other_pools"] = sorted(p for p in ledger.pools(song) if p != rotation)
                row["match"]["global_count_30d"] = len(ledger.plays(song, month, d))
            else:
                row["match"] = None
                row["candidates"] = [self._found(t) for t in tracks[:3]]
            out.append(row)
        found = sum(1 for r in out if r["match"])
        return {"results": out, "found": found, "not_found": len(out) - found}

    @_boundary
    async def pool_add(
        self,
        rotation: str,
        uri: str,
        movement: int,
        note: str,
        debut: bool = True,
        allow_owned: bool = False,
        actor: str = "chat",
        lang: str | None = None,
    ) -> Json:
        async with self._lock(rotation):
            cfg = self._cfg(rotation)
            actor = self._actor(actor)
            lang = self._lang(lang)
            if not 1 <= movement <= cfg["movements"]:
                raise ToolError(f"movement must be between 1 and {cfg['movements']}")
            note = self._text(note, "note", NOTE_MAX)
            if not note:
                raise ToolError("note must say in one line why the track fits the rotation")
            track = await self._client.get_item("track", uri, market=cfg["market"])
            if not track:
                raise ToolError(f"track not found: {uri}")
            if track.get("is_playable") is False:
                raise ToolError(f"{track['name']} is not playable in market {cfg['market']}")
            await self._ensure_library_index(cfg, refresh=False)
            check = self._check_track(rotation, track)
            if check["in_pool"]:
                m = check["pool_match"]
                state = "active" if m["active"] else "inactive"
                raise ToolError(
                    f"already in the pool as {m['artist']} - {m['title']} ({m['source']}, {state})"
                )
            if cfg["exclusive"] and check["on_live_lists"]:
                w = check["on_live_lists"][0]
                raise ToolError(
                    f"{track['name']} is on the {w['rotation']} list of {w['date']}, and this "
                    "rotation is exclusive: pick another track"
                )
            if check["playlists"] and not allow_owned:
                names = ", ".join(p["playlist_name"] for p in check["playlists"])
                raise ToolError(
                    f"{track['name']} is already on your playlist(s): {names}. "
                    "Pick another track, or pass allow_owned=true to add it anyway."
                )
            today = self._today(cfg).isoformat()
            active = self._pool_view(rotation, before=None, active_only=True)
            artists = track.get("artists") or ["Unknown"]
            row = {
                **recording_fields(track, artists, norm_key(track["name"], artists[0])),
                "movement": movement,
                "src_position": NEW_SRC_POSITION,
                "source": "new",
                "added_on": today,
                "debut_on": today if debut else None,
                "active": True,
                "count_offset": min((r["play_count"] for r in active), default=0),
                "note": note,
                "lang": lang,
            }
            self._store.add_pool_track(rotation, row)
            self._store.add_event(rotation, track["id"], "added", actor, note)
            log.info("rotation %s: added %s - %s (%s)", rotation, artists[0], track["name"], actor)
            out = {**row, "play_count": row["count_offset"], "last_played": None}
            day = self._today(cfg)
            ledger = self._ledger(day, COUNT_DAYS)
            song = ledger.group(rotation, track["id"])
            out["other_pools"] = sorted(p for p in ledger.pools(song) if p != rotation)
            out["global_count_30d"] = len(ledger.plays(song, self._since(day, COUNT_DAYS), today))
            if cfg["pool_playlist_id"]:
                err = await self._sync_pool_playlist(cfg, add=[track["uri"]])
                out["pool_playlist"] = err or "added"
            return out

    @_boundary
    async def generate(
        self,
        rotation: str,
        date: str | None = None,
        dry_run: bool = False,
        force: bool = False,
        exclude: list[str] | None = None,
        pin: list[Json] | None = None,
    ) -> Json:
        async with self._lock(rotation), self._generate_lock:
            return await self._generate(rotation, date, dry_run, force, exclude, pin)

    def _run_pins(
        self, cfg: Json, day: dt.date, by_id: dict[str, Json], held: dict[str, str], pin: list[Any]
    ) -> list[Json]:
        """This run's exact-track pins as engine position rules. Each must be an active pool track,
        not held back, and not played within the last exclude_periods (R1 is never relaxed)."""
        if len(pin) > cfg["track_count"]:
            raise ToolError(f"at most {cfg['track_count']} pins")
        out: list[Json] = []
        for p in pin:
            if not isinstance(p, dict) or "position" not in p or "uri" not in p:
                raise ToolError("each pin needs position (1-based, 'first' or 'last') and uri")
            pos = self._position(p["position"], cfg["track_count"])
            tid = parse_id(str(p["uri"]))
            row = by_id.get(tid)
            if row is None:
                raise ToolError(
                    f"pinned {str(p['uri'])[:ECHO_MAX]} is not an active track of this pool"
                )
            if tid in held:
                raise ToolError(f"{row['title']} is pinned and held back ({held[tid]})")
            last = row["last_played"]
            if last:
                gap = engine.gap_of({"last": dt.date.fromisoformat(last)}, day, cfg["period_days"])
                if engine.bucket_of(gap, cfg["exclude_periods"], cfg["rested_periods"]) == "X":
                    raise ToolError(
                        f"{row['title']} played on {last}: no repeat within "
                        f"{cfg['exclude_periods']} periods (R1)"
                    )
            if any(o["position"] == pos or o["track_id"] == tid for o in out):
                raise ToolError(f"pin at position {pos} repeats a position or a track")
            out.append({"position": pos, "artist": row["primary_artist"], "track_id": tid})
        return out

    async def _generate(
        self,
        rotation: str,
        date: str | None,
        dry_run: bool,
        force: bool,
        exclude: list[str] | None = None,
        pin: list[Json] | None = None,
    ) -> Json:
        cfg = self._cfg(rotation)
        day = self._date(cfg, date)
        d = day.isoformat()
        today = self._today(cfg)
        if not dry_run and day > today:
            raise ToolError(f"real runs are for today ({today}); use dry_run=true to preview {d}")
        if not dry_run and day < today and not force:
            raise ToolError(f"{d} is in the past; pass force=true to regenerate it")
        existing = self._store.run(rotation, d)
        if existing and not force and not dry_run:
            return self._run_result(rotation, existing)

        pool = self._pool_view(rotation, before=d, active_only=True)
        if not pool:
            raise ToolError("the pool is empty: run rotation_seed first")
        by_id = {r["track_id"]: r for r in pool}
        # A new song debuts on the first run on or after the day it was added (a rotation that
        # does not run that day still owes it); one added with debut=false sits that day out.
        debut_ids = {
            r["track_id"]
            for r in pool
            if r["debut_on"] and r["debut_on"] <= d and r["last_played"] is None
        }
        held: dict[str, str] = {
            r["track_id"]: "added today without a debut"
            for r in pool
            if r["source"] == "new" and r["added_on"] == d and not r["debut_on"]
        }
        removed: list[Json] = []
        if cfg["quarantine_playlist_id"]:
            removed, quarantine_notes = await self._removed_by_user(rotation, by_id)
            for q in removed:
                held[q["track_id"]] = f"removed from {q['playlist_name']}: quarantined"
        else:
            quarantine_notes = []
        if len(exclude or []) > TRACK_COUNT_MAX:
            raise ToolError(f"at most {TRACK_COUNT_MAX} tracks to exclude")
        exclude_unknown = []
        for uri in exclude or []:
            tid = parse_id(uri)
            if tid in by_id:
                held[tid] = "excluded for this run"
            elif self._store.pool_track(rotation, tid) is None:
                exclude_unknown.append(str(uri)[:ECHO_MAX])
        if cfg["exclusive"]:
            live = self._live_index(rotation)
            for r in pool:
                hits = self._live_hits(live, r["track_id"], r["isrc"], r["title_key"])
                if hits and r["track_id"] not in held:
                    held[r["track_id"]] = f"on the {hits[0]['rotation']} list of {hits[0]['date']}"
        ecfg = engine_config(cfg, day)
        skip = skipped_movements(cfg, day)
        for tid in debut_ids:  # owed to the next run that plays its movement
            if by_id[tid]["movement"] in skip and tid not in held:
                held[tid] = f"debut waits: movement {by_id[tid]['movement']} is skipped on weekends"
        period = cfg["period_days"]
        rng = random.Random(f"{rotation}:{d}")  # same seed => dry run and real run agree
        pins = self._run_pins(cfg, day, by_id, held, pin or [])
        # The global rest comes after the pins were checked, so a pin can override it.
        rest_days = self._global_cfg()["global_rest_days"]
        ledger, rest = None, None
        if rest_days:
            ledger = self._ledger(day, max(rest_days + 1, COUNT_DAYS))
            pinned_ids = {p["track_id"] for p in pins}
            rest = self._global_rest(ledger, rotation, day, pool, held, pinned_ids, rest_days)
        pinned_at = {p["position"] for p in pins}
        rules = [r for r in cfg.get("position_rules") or [] if r["position"] not in pinned_at]
        rules += pins
        candidates = [self._engine_track(r, cfg["movements"]) for r in pool]
        for t in candidates:
            if t["id"] in held:
                t["active"] = False
        order_rng, openers = None, []
        if cfg["order"] == "shuffle":  # a stream of its own: the picking stays as it was
            order_rng = random.Random(f"{rotation}:{d}:order")
            openers = self._store.artists_at(rotation, opener_position(cfg), d, OPENER_RUNS)
        sel = engine.select(
            candidates,
            day,
            rng,
            ecfg,
            debut_ids,
            position_rules=rules,
            order_rng=order_rng,
            recent_openers=openers,
        )

        tracks = []
        for pos, t in enumerate(sel.tracks, 1):
            row = by_id[t["id"]]
            gap = engine.gap_of(t, day, period)
            bucket = engine.bucket_of(gap, ecfg["exclude_periods"], ecfg["rested_periods"])
            tracks.append(
                {
                    "position": pos,
                    "track_id": t["id"],
                    "uri": row["uri"],
                    "title": row["title"],
                    "artist": row["primary_artist"],
                    "movement": sel.movements[t["id"]],
                    "bucket": "debut" if t["id"] in debut_ids else BUCKET_LABEL.get(bucket, bucket),
                    "gap": None if gap == engine.NEVER_PLAYED else gap,
                }
            )
        chosen = {t["track_id"] for t in tracks}
        counts_after = [r["play_count"] + (r["track_id"] in chosen) for r in pool]
        last_new = self._store.last_new_song_date(rotation)
        report = {
            "date": d,
            "period_days": period,
            "exclude_periods": ecfg["exclude_periods"],
            "rested_periods": ecfg["rested_periods"],
            "tracks": len(tracks),
            # R1 to R3 keep their default names; their bands follow exclude_periods
            "R1_gap_1_2": sum(
                1 for t in tracks if t["gap"] is not None and t["gap"] <= ecfg["exclude_periods"]
            ),
            "R2_gap_3_4": {"value": sel.report["R2_gap_3_4"], "max": ecfg["cap_3_4"]},
            "R3_gap_3_5": {"value": sel.report["R3_gap_3_5"], "max": ecfg["cap_3_5"]},
            "R4_rested": {"value": sel.report["R4_rested"], "min": ecfg["min_fresh"]},
            "R5_days_since_new": (day - dt.date.fromisoformat(last_new)).days if last_new else None,
            "R6_count_spread": max(counts_after, default=0) - min(counts_after, default=0),
            "artist_max": sel.report["artist_max"],
            "relaxations": sel.relaxations,
        }
        if skip:
            report["skipped_movements"] = skip
        if ledger is not None and rest is not None:
            month = self._since(day, COUNT_DAYS)
            rest["max_count_30d"] = max(  # this list included
                (
                    len(
                        ledger.plays(ledger.group(rotation, t["track_id"]), month, d, (rotation, d))
                    )
                    + 1
                    for t in tracks
                ),
                default=0,
            )
            report["global_rest"] = rest
        if cfg["lang_max_pct"]:
            report["languages"] = sel.report["languages"]
        if cfg["vintage_before"]:
            report["vintage"] = {
                "before": cfg["vintage_before"],
                "value": sel.report["vintage"],
                "max": cfg["vintage_max"],
            }
        if rules:
            by_pos = {t["position"]: t for t in tracks}
            report["position_rules"] = []
            for r in sorted(rules, key=lambda r: r["position"]):
                t = by_pos.get(r["position"])
                if r.get("track_id"):
                    met = t is not None and t["track_id"] == r["track_id"]
                else:
                    met = t is not None and t["artist"].casefold() == r["artist"].casefold()
                entry = {
                    "position": r["position"],
                    "artist": r["artist"],
                    "met": met,
                    "track": t["title"] if t else None,
                    "from_movement": by_id[t["track_id"]]["movement"] if t else None,
                }
                if r.get("track_id"):
                    entry["pinned"] = by_id[r["track_id"]]["title"]
                report["position_rules"].append(entry)
        name = self._name(cfg, day)
        description = self._description(report, [t for t in tracks if t["bucket"] == "debut"])
        result = {
            "rotation": rotation,
            "date": d,
            "dry_run": dry_run,
            "playlist_name": name,
            "description": description,
            "tracks": tracks,
            "rule_report": report,
            "relaxations": sel.relaxations,
            "held_back": [
                {
                    "uri": by_id[tid]["uri"],
                    "title": by_id[tid]["title"],
                    "artist": by_id[tid]["primary_artist"],
                    "reason": why,
                }
                for tid, why in held.items()
            ],
        }
        if exclude_unknown:
            result["exclude_not_in_pool"] = exclude_unknown
        if quarantine_notes:
            result["quarantine_notes"] = quarantine_notes
        if dry_run:
            return result
        if removed:  # the removals stand whatever happens to today's list
            result["quarantined"] = await self._quarantine(rotation, cfg, removed, by_id)

        # Spotify first. The store is written only once the playlist exists, in one transaction
        # that also drops the replaced records of a forced run, so history is never lost half-way.
        # A forced run refills the date's playlist while it exists: same link, and whatever was
        # set in the app (private) stays. Anything going wrong there falls back to a new playlist.
        uris = [t["uri"] for t in tracks]
        pid, refilled = None, False
        if existing and existing["playlist_removed_at"] is None:
            try:
                await self._client.replace_playlist_items(existing["playlist_id"], uris)
                pid, refilled = existing["playlist_id"], True
            except ToolError as exc:
                log.warning("rotation %s: refill failed, creating anew: %s", rotation, exc)
        if pid is None:
            created = await self._client.create_playlist(
                name, public=False, description=description
            )
            pid = created["id"]
            await self._client.add_playlist_items(pid, uris)
        # `public: false` is sent on create and again here, but Spotify ignores it for API-created
        # playlists (README, "Privacy"); the state it actually reports is read back below.
        await self._client.set_playlist_details(
            pid, name=name if refilled else None, public=False, description=description
        )
        self._store.record_run(
            rotation,
            {
                "run_date": d,
                "playlist_id": pid,
                "playlist_name": name,
                "rule_report": report,
                "relaxations": sel.relaxations,
            },
            [
                {
                    "position": t["position"],
                    "track_id": t["track_id"],
                    "movement": t["movement"],
                    "gap_at_pick": t["gap"],
                    "bucket": t["bucket"],
                }
                for t in tracks
            ],
            replace=existing is not None,
        )
        log.info(
            "rotation %s: %s %s (%s), relaxations=%r",
            rotation,
            "refilled" if refilled else "created",
            name,
            pid,
            sel.relaxations,
        )
        try:
            readback = await self._client.get_playlist(pid)
            is_public = readback.get("public") if readback else None
        except ToolError as exc:
            log.warning("rotation: could not read back %s: %s", pid, exc)
            is_public = None
        # Now the playlist of a forced run, and any orphan of an attempt that failed after creating
        # its playlist. Only playlists this service wrote are touched: same name AND our description
        # marker, never the one just created.
        replaced = []
        if existing and existing["playlist_id"] != pid:
            await self._unfollow_quietly(existing["playlist_id"], "forced regeneration")
            replaced.append(existing["playlist_id"])
        marker = self._marker(d)
        for pl in await self._owned_playlists():
            if pl["id"] == pid or pl["id"] in replaced or pl["name"] != name:
                continue
            if (pl.get("description") or "").startswith(marker):
                await self._unfollow_quietly(pl["id"], "orphan from an earlier attempt")
        try:
            retention = await self._apply_retention(rotation, cfg, today)
        except Exception as exc:  # the run already succeeded; retention must not undo that
            log.warning("rotation %s: retention failed: %s", rotation, exc)
            retention = {"removed": [], "errors": [{"error": f"retention failed: {exc}"}]}
        return {
            **result,
            "playlist_id": pid,
            "playlist_url": f"https://open.spotify.com/playlist/{pid}",
            "refilled": refilled,  # a forced run kept the date's playlist and replaced its tracks
            "public": is_public,  # as Spotify reports it; None if the read-back failed
            "retention": retention,
        }

    @_boundary
    async def pool_set_active(
        self, rotation: str, uri: str, active: bool, reason: str = "", actor: str = "chat"
    ) -> Json:
        async with self._lock(rotation):
            cfg = self._cfg(rotation)
            actor = self._actor(actor)
            reason = self._text(reason, "reason", NOTE_MAX)
            tid = parse_id(uri)
            row = self._store.pool_track(rotation, tid)
            if row is None:
                raise ToolError(f"{uri} is not in the {rotation} pool")
            if row["active"] == active:
                return {**row, "changed": False}
            self._store.set_active(rotation, tid, active)
            event = "reactivated" if active else "deactivated"
            self._store.add_event(rotation, tid, event, actor, reason or None)
            sync = await self._sync_pool_playlist(
                cfg, add=[row["uri"]] if active else [], remove=[] if active else [row["uri"]]
            )
            log.info(
                "rotation %s: %s %s - %s (%s)",
                rotation,
                event,
                row["primary_artist"],
                row["title"],
                actor,
            )
            out = {**self._store.pool_track(rotation, tid), "changed": True}
            if cfg["pool_playlist_id"]:
                out["pool_playlist"] = sync or ("added" if active else "removed")
            return out

    @_boundary
    async def pool_list(
        self, rotation: str, active_only: bool = True, sort: str = "count"
    ) -> list[Json]:
        today = self._today(self._cfg(rotation))
        keys = {
            "count": lambda r: (r["play_count"], r["last_played"] or "", r["title"]),
            "last_played": lambda r: (r["last_played"] or "", r["play_count"], r["title"]),
            "movement": lambda r: (r["movement"], r["src_position"], r["title"]),
        }
        if sort not in keys:
            raise ToolError("sort must be count, last_played or movement")
        rows = sorted(
            self._pool_view(rotation, before=None, active_only=active_only), key=keys[sort]
        )
        ledger = self._ledger(today, COUNT_DAYS)
        month, d = self._since(today, COUNT_DAYS), today.isoformat()
        out = []
        for r in rows:
            song = ledger.group(rotation, r["track_id"])
            out.append(
                {
                    "uri": r["uri"],
                    "title": r["title"],
                    "artist": r["primary_artist"],
                    "movement": r["movement"],
                    "source": r["source"],
                    "active": r["active"],
                    "play_count": r["play_count"],
                    "last_played": r["last_played"],
                    "added_on": r["added_on"],
                    "note": r["note"],
                    "shared": ledger.shared(song),
                    "global_count_30d": len(ledger.plays(song, month, d)),
                }
            )
        return out

    @_boundary
    async def history(self, rotation: str, days: int = 14) -> list[Json]:
        cfg = self._cfg(rotation)
        days = min(max(0, days), HISTORY_DAYS_MAX)
        since = (self._today(cfg) - dt.timedelta(days=days)).isoformat()
        out = []
        for run in self._store.runs_since(rotation, since):
            out.append(
                {
                    "date": run["run_date"],
                    "playlist_id": run["playlist_id"],
                    "playlist_name": run["playlist_name"],
                    "playlist_removed": run["playlist_removed_at"] is not None,
                    "relaxations": run["relaxations"],
                    "tracks": [
                        {
                            "position": t["position"],
                            "uri": t["uri"],
                            "title": t["title"],
                            "artist": t["primary_artist"],
                            "movement": t["movement"],
                            "bucket": t["bucket"],
                            "gap": t["gap_at_pick"],
                        }
                        for t in self._store.run_tracks(rotation, run["run_date"])
                    ],
                }
            )
        return out

    @_boundary
    async def seed(
        self,
        rotation: str,
        playlist_ids: list[str],
        actor: str = "chat",
        reset: bool = False,
        confirm: str = "",
        lang: str | None = None,
    ) -> Json:
        async with self._lock(rotation):
            actor = self._actor(actor)
            lang = self._lang(lang)
            if not ROTATION_RE.match(rotation):
                raise ToolError("rotation must be 1-32 characters of a-z, 0-9, '-' or '_'")
            if not playlist_ids:
                raise ToolError("pass at least one playlist id")
            if reset and confirm != rotation:
                raise ToolError(
                    f"reset wipes the pool and the run history of {rotation!r}: pass confirm={rotation!r}"
                )
            if self._store.get_config(rotation) is None:
                # A new rotation needs no code: it starts from BASE (or its named defaults) and
                # is tuned afterwards with rotation_config.
                self._store.put_config(rotation, dict(defaults.config_for(rotation)))
            cfg = self._cfg(rotation)
            # Fetch everything before touching the store, so a bad id or a Spotify error changes nothing.
            fetched = [
                (
                    f"Vol {ROMAN[i]}" if i < len(ROMAN) else f"playlist {i + 1}",
                    await self._all_playlist_items(pid),
                )
                for i, pid in enumerate(playlist_ids)
            ]
            today = self._today(cfg).isoformat()
            active = [] if reset else self._pool_view(rotation, before=None, active_only=True)
            offset = min((r["play_count"] for r in active), default=0)
            seen_ids: set[str] = set()
            seen_isrcs: set[str] = set()
            seen_keys: set[str] = set()
            rows: list[Json] = []
            events: list[tuple[str, str, str, str | None]] = []
            skipped: list[Json] = []
            for source, items in fetched:
                for pos, item in enumerate(items, 1):
                    t = item.get("item") or {}
                    if not t.get("id") or not t.get("artists"):
                        skipped.append({"source": source, "position": pos, "reason": "unavailable"})
                        continue
                    key = norm_key(t["name"], t["artists"][0])
                    isrc = t.get("isrc")
                    dup = None if reset else self._store.pool_match(rotation, t["id"], isrc, key)
                    where = (
                        dup["source"]
                        if dup
                        else (
                            "this import"
                            if t["id"] in seen_ids
                            or key in seen_keys
                            or (isrc and isrc in seen_isrcs)
                            else None
                        )
                    )
                    if where:
                        skipped.append(
                            {
                                "source": source,
                                "position": pos,
                                "title": t["name"],
                                "reason": f"already in the pool from {where}",
                            }
                        )
                        continue
                    seen_ids.add(t["id"])
                    seen_keys.add(key)
                    if isrc:
                        seen_isrcs.add(isrc)
                    rows.append(
                        {
                            **recording_fields(t, t["artists"], key),
                            "movement": movement_for(pos, len(items), cfg["movements"]),
                            "src_position": pos,
                            "source": source,
                            "added_on": today,
                            "debut_on": None,
                            "active": True,
                            "count_offset": offset,
                            "note": None,
                            "lang": lang,
                        }
                    )
                    events.append((t["id"], "added", actor, f"seeded from {source}"))
            snapshot = self._store.snapshot("reset") if reset else None
            cleared = self._store.add_pool_tracks(rotation, rows, events, clear=reset)
            pool = self._store.pool(rotation)
            log.info(
                "rotation %s: seeded %d tracks (%d skipped)", rotation, len(rows), len(skipped)
            )
            out = {
                "imported": len(rows),
                "skipped": skipped,
                "pool_size": len(pool),
                "by_movement": dict(sorted(Counter(r["movement"] for r in pool).items())),
            }
            if reset:
                out["reset"] = cleared
                out["snapshot"] = snapshot
            return out

    @_boundary
    async def pool_update(
        self,
        rotation: str,
        uri: str,
        movement: int | None = None,
        note: str | None = None,
        actor: str = "chat",
        lang: str | None = None,
    ) -> Json:
        async with self._lock(rotation):
            cfg = self._cfg(rotation)
            actor = self._actor(actor)
            tid = parse_id(uri)
            row = self._store.pool_track(rotation, tid)
            if row is None:
                raise ToolError(f"{uri} is not in the {rotation} pool")
            changes: Json = {}
            if movement is not None:
                if not 1 <= movement <= cfg["movements"]:
                    raise ToolError(f"movement must be between 1 and {cfg['movements']}")
                changes["movement"] = movement
            if note is not None:
                changes["note"] = self._text(note, "note", NOTE_MAX) or None
            if lang is not None:
                changes["lang"] = self._lang(lang)
            if not changes:
                return {**row, "changed": []}
            self._store.update_pool_track(rotation, tid, changes)
            what = ", ".join(f"{k}={v!r}" for k, v in changes.items())[:NOTE_MAX]
            self._store.add_event(rotation, tid, "updated", actor, what)
            return {**self._store.pool_track(rotation, tid), "changed": sorted(changes)}

    @_boundary
    async def pool_replace(
        self, rotation: str, uri: str, new_uri: str, reason: str = "", actor: str = "chat"
    ) -> Json:
        """Give a pool track another recording of the same song (a live take for the studio one).
        It keeps its play history, movement, note, language, on/off state and events. The dated
        lists already on Spotify keep the recording they were made with, and the quarantine
        check and exclusivity recognise it there."""
        async with self._lock(rotation):
            cfg = self._cfg(rotation)
            actor = self._actor(actor)
            reason = self._text(reason, "reason", NOTE_MAX)
            old_id = parse_id(uri)
            row = self._store.pool_track(rotation, old_id)
            if row is None:
                raise ToolError(f"{uri} is not in the {rotation} pool")
            track = await self._client.get_item("track", new_uri, market=cfg["market"])
            if not track:
                raise ToolError(f"track not found: {new_uri}")
            if track["id"] == old_id:
                raise ToolError(f"{track['name']} is already the recording in the pool")
            artists = track.get("artists") or ["Unknown"]
            key = norm_key(track["name"], artists[0])
            dup = self._store.pool_match(
                rotation, track["id"], track.get("isrc"), key, other_than=old_id
            )
            if dup:
                state = "active" if dup["active"] else "inactive"
                raise ToolError(
                    f"already in the pool as {dup['primary_artist']} - {dup['title']} "
                    f"({dup['source']}, {state})"
                )
            if not same_song({"title": track["name"], "artists": artists}, row):
                raise ToolError(
                    f"{artists[0]} - {track['name']} is not a recording of "
                    f"{row['primary_artist']} - {row['title']}: the title and one artist must "
                    "match. For another song, switch this one off with rotation_pool_set_active "
                    "and add the new one with rotation_pool_add."
                )
            if track.get("is_playable") is False:
                raise ToolError(f"{track['name']} is not playable in market {cfg['market']}")
            new = recording_fields(track, artists, key)
            was = f"was {row['uri']} ({row['primary_artist']} - {row['title']})"
            why = f"{was}: {reason}" if reason else was
            self._store.replace_pool_track(rotation, old_id, new, actor, why[:NOTE_MAX])
            log.info(
                "rotation %s: replaced %s - %s with %s (%s)",
                rotation,
                row["primary_artist"],
                row["title"],
                track["uri"],
                actor,
            )
            view = self._pool_view(rotation, before=None, active_only=False)
            out = {
                **next(r for r in view if r["track_id"] == track["id"]),
                "replaced": {
                    "uri": row["uri"],
                    "title": row["title"],
                    "release_year": row["release_year"],
                },
                "note_on_lists": "dated lists already on Spotify keep the old recording until "
                "retention removes them; swapping it there by hand is fine",
            }
            if cfg["pool_playlist_id"] and row["active"]:
                err = await self._sync_pool_playlist(cfg, add=[track["uri"]], remove=[row["uri"]])
                out["pool_playlist"] = err or "replaced"
            return out

    @_boundary
    async def pool_set_lang(
        self, rotation: str, uris: list[str], lang: str, actor: str = "chat"
    ) -> Json:
        """Set the language of many pool tracks at once ('' marks them unknown)."""
        async with self._lock(rotation):
            self._cfg(rotation)
            actor = self._actor(actor)
            code = self._lang(lang)
            if not uris or len(uris) > TRACK_COUNT_MAX:
                raise ToolError(f"pass 1-{TRACK_COUNT_MAX} uris")
            changed, not_in_pool = 0, []
            for uri in uris:
                tid = parse_id(uri)
                row = self._store.pool_track(rotation, tid)
                if row is None:
                    not_in_pool.append(uri)
                    continue
                if row["lang"] != code:
                    self._store.update_pool_track(rotation, tid, {"lang": code})
                    self._store.add_event(rotation, tid, "updated", actor, f"lang={code!r}")
                    changed += 1
            return {"lang": code, "changed": changed, "not_in_pool": not_in_pool}

    @_boundary
    async def pool_enrich(self, rotation: str, limit: int = 50) -> Json:
        """Look up the release year of up to `limit` pool tracks that have none yet: one pass at
        a time across rotations, paced. A rate limit ends the pass early, keeps what it filled
        and says in `rate_limited` when to go on."""
        async with self._lock(rotation), self._enrich_lock:
            cfg = self._cfg(rotation)
            limit = min(max(1, limit), ENRICH_MAX)
            filled, unknown, not_found, limited = 0, 0, [], None
            for i, row in enumerate(self._store.missing_years(rotation, limit)):
                if i:
                    await asyncio.sleep(ENRICH_PAUSE_S)
                try:
                    track = await self._client.get_item("track", row["uri"], market=cfg["market"])
                except RateLimitedError as exc:
                    limited = self._rate_limited(cfg, exc.retry_after)
                    break
                except ToolError as exc:
                    if "404" not in str(exc):
                        raise
                    track = None
                year = release_year((track or {}).get("release_date"))
                if track is None:
                    not_found.append(row["uri"])
                self._store.update_pool_track(rotation, row["track_id"], {"release_year": year})
                filled += year > 0
                unknown += year == 0
            left = len(self._store.missing_years(rotation, POOL_FLOOR_MAX))
            out = {"filled": filled, "unknown": unknown, "not_found": not_found, "left": left}
            if limited:
                out["rate_limited"] = limited
            return out

    def _rate_limited(self, cfg: Json, retry_after: float) -> Json:
        secs = retry_after if 0 <= retry_after <= RETRY_AFTER_MAX_S else RETRY_AFTER_MAX_S
        until = self._now(ZoneInfo(cfg["timezone"])) + dt.timedelta(seconds=secs)
        return {
            "retry_after_s": int(secs + 0.999),
            "until": until.strftime("%Y-%m-%d %H:%M %Z"),
            "note": "Spotify blocks track lookups until then: what was filled is kept, call "
            "again after it",
        }

    @_boundary
    async def delete(self, rotation: str, confirm: str = "") -> Json:
        """Two steps: without confirm, report what would go and the exact token to pass; with
        the matching token, snapshot the database and delete the rotation."""
        async with self._lock(rotation):
            if self._store.get_config(rotation) is None:
                raise ToolError(f"rotation {rotation!r} does not exist")
            counts = self._store.counts(rotation)
            token = f"{rotation}:{counts['pool']}:{counts['daily_runs']}"
            if not confirm:
                return {
                    "deleted": False,
                    "rotation": rotation,
                    "rows": counts,
                    "confirm": token,
                    "note": "call again with this exact confirm to delete; playlists on Spotify stay",
                }
            if confirm != token:
                raise ToolError(
                    "confirm does not match; call without confirm to get the current token"
                )
            snapshot = self._store.snapshot("delete")
            rows = self._store.delete_rotation(rotation)
            log.info("rotation %s: deleted %r", rotation, rows)
            return {
                "deleted": True,
                "rotation": rotation,
                "rows": rows,
                "snapshot": snapshot,
                "note": "playlists on Spotify were not touched",
            }

    @_boundary
    async def global_config(self, global_rest_days: int | None = None) -> Json:
        """Read or change the server-wide settings. Held with the generate lock, so a run sees
        one setting from start to end."""
        async with self._generate_lock:
            cfg = self._global_cfg()
            changed = []
            if global_rest_days is not None:
                v = global_rest_days
                if not is_int(v) or not 0 <= v <= GLOBAL_REST_MAX:
                    raise ToolError(f"global_rest_days must be 0-{GLOBAL_REST_MAX}; 0 turns it off")
                if v != cfg["global_rest_days"]:
                    self._store.put_global_config(
                        {**self._store.global_config(), "global_rest_days": v}
                    )
                    cfg["global_rest_days"] = v
                    changed.append("global_rest_days")
                    log.info("rotation: global_rest_days set to %d", v)
            return {"config": cfg, "changed": changed}

    @_boundary
    async def global_counts(
        self, days: int = COUNT_DAYS, shared_only: bool = False, limit: int = 100
    ) -> Json:
        """Every pool song with its plays across rotations: no Spotify call, the store only."""
        if not is_int(days) or not 1 <= days <= COUNTS_DAYS_MAX:
            raise ToolError(f"days must be 1-{COUNTS_DAYS_MAX}")
        if not is_int(limit) or not 1 <= limit <= COUNTS_LIMIT_MAX:
            raise ToolError(f"limit must be 1-{COUNTS_LIMIT_MAX}")
        today = self._global_today()
        rest_days = self._global_cfg()["global_rest_days"]
        ledger = self._ledger(today, max(days, rest_days + 1))
        start, rest_since, d = (
            self._since(today, days),
            self._since(today, rest_days + 1),
            today.isoformat(),
        )
        out: list[Json] = []
        everyone = ledger.songs()
        for song in everyone:
            shared = ledger.shared(song)
            if shared_only and not shared:
                continue
            rows = ledger.rows(song)
            head = next((r for r in rows if r["active"]), rows[0])
            plays = ledger.plays(song, start, d)
            seen = ledger.plays(song, "", d)  # also before the window, for the rest
            entry: Json = {
                "title": head["title"],
                "artist": head["primary_artist"],
                "uri": head["uri"],
                "pools": {
                    p: "active" if on else "off" for p, on in sorted(ledger.pools(song).items())
                },
                "shared": shared,
                "plays": dict(sorted(Counter(by for _, by in plays).items())),
                "total": len(plays),
                "last_play": {"date": seen[0][0], "by": seen[0][1]} if seen else None,
            }
            if rest_days and shared and seen and seen[0][0] >= rest_since:
                free = dt.date.fromisoformat(seen[0][0]) + dt.timedelta(days=rest_days + 1)
                entry["resting_until"] = (free - dt.timedelta(days=1)).isoformat()
                entry["free_from"] = free.isoformat()
            out.append(entry)
        out.sort(key=lambda e: e["title"])
        out.sort(key=lambda e: (e["total"], (e["last_play"] or {}).get("date", "")), reverse=True)
        return {
            "date": d,
            "days": days,
            "global_rest_days": rest_days,
            "songs_in_pools": len(everyone),
            "shared_songs": sum(1 for s in everyone if ledger.shared(s)),
            "resting": sum(1 for e in out if "free_from" in e),
            "songs": out[:limit],
        }

    @_boundary
    async def count_playlist(self, playlist_id: str, date: str) -> Json:
        """Count a hand-built list of yours as played on `date`, once: every track on it gets one
        play in the global counts. A rotation's dated list is counted by its run already. Spotify
        is read before the generate lock is taken, so a slow read never holds up a run."""
        today = self._global_today()
        try:
            day = dt.date.fromisoformat(str(date))
        except ValueError:
            raise ToolError(f"date must be YYYY-MM-DD, got {str(date)[:ECHO_MAX]!r}") from None
        if day > today:
            raise ToolError(f"{day} is in the future: count a list once it was played")
        if not str(playlist_id).strip():
            raise ToolError("pass the id of a hand-built playlist of yours")
        pid = parse_id(str(playlist_id))
        if self._store.is_run_playlist(pid):
            raise ToolError("that is a rotation's dated list: its run counts it already")

        def already(done: Json) -> Json:
            return {
                "counted": False,
                "playlist": done["playlist_name"],
                "date": done["play_date"],
                "tracks": done["tracks"],
                "note": "this list is counted already; nothing changed",
            }

        done = self._store.list_counted(pid)
        if done:
            return already(done)
        _, pl = await self._owned_playlist(pid, "playlist_id") or (pid, {})
        total = pl.get("tracks")
        if not is_int(total):  # fail closed: without its size the read would be unbounded
            raise ToolError("Spotify did not report the playlist's size; try again later")
        if total > LIST_TRACKS_MAX:
            raise ToolError(f"a hand-built list to count may hold at most {LIST_TRACKS_MAX} tracks")
        items = await self._all_playlist_items(pid)
        tracks = [
            {
                "track_id": t["id"],
                "isrc": t.get("isrc"),
                "title": t["name"],
                "artists": t.get("artists") or [],
            }
            for t in ((i.get("item") or {}) for i in items[:LIST_TRACKS_MAX])
            if t.get("id") and t.get("name")
        ]
        if not tracks:
            raise ToolError("the playlist holds no track to count")
        # Spotify text: it shows up in held_back reasons, so one plain line only.
        name = plain_text(str(pl.get("name") or ""), ECHO_MAX) or pid
        async with self._generate_lock:
            done = self._store.list_counted(pid)  # a second call that came in meanwhile
            if done:
                return already(done)
            self._store.add_list_plays(pid, name, day.isoformat(), tracks)
        log.info("rotation: counted %s, %d tracks, as played on %s", pid, len(tracks), day)
        return {
            "counted": True,
            "playlist": name,
            "date": day.isoformat(),
            "tracks": len(tracks),
            "skipped": len(items) - len(tracks),
        }

    @_boundary
    async def config(self, rotation: str, **updates: Any) -> Json:
        async with self._lock(rotation):
            cfg = self._cfg(rotation)
            changes = {k: v for k, v in updates.items() if v is not None}
            unknown = sorted(set(changes) - set(defaults.EDITABLE))
            if unknown:
                raise ToolError(f"not editable: {', '.join(unknown)}")
            for key in (
                "artist_cap",
                "max_pool_tracks_per_artist",
                "retention_days",
                "pool_floor",
                "new_song_then_every_days",
                "track_count",
                "movements",
                "per_movement",
                "period_days",
            ):
                v = changes.get(key)
                if v is not None and (not is_int(v) or v < 1):
                    raise ToolError(f"{key} must be a positive integer")
            for key, cap in (
                ("track_count", TRACK_COUNT_MAX),
                ("period_days", PERIOD_DAYS_MAX),
                ("retention_days", RETENTION_DAYS_MAX),
                ("new_song_then_every_days", NEW_SONG_EVERY_DAYS_MAX),
                ("pool_floor", POOL_FLOOR_MAX),
            ):
                if key in changes and changes[key] > cap:
                    raise ToolError(f"{key} must be at most {cap}")
            if "pool_playlist_id" in changes:
                changes["pool_playlist_id"] = await self._owned_playlist_id(
                    changes["pool_playlist_id"], "pool_playlist_id"
                )
            if "vintage_before" in changes:
                vb = changes["vintage_before"]
                if vb == 0:
                    changes["vintage_before"] = None
                elif not is_int(vb) or not YEAR_MIN <= vb <= YEAR_MAX:
                    raise ToolError(
                        f"vintage_before must be a year {YEAR_MIN}-{YEAR_MAX}, or 0 to clear"
                    )
            vm = changes.get("vintage_max")
            if vm is not None and (not is_int(vm) or vm < 0):
                raise ToolError("vintage_max must be 0 or more")
            if "lang_max_pct" in changes:
                lm = changes["lang_max_pct"]
                if not isinstance(lm, dict) or not all(
                    isinstance(k, str) and LANG_RE.match(k) and is_int(v) and 1 <= v <= 100
                    for k, v in lm.items()
                ):
                    raise ToolError(
                        'lang_max_pct must map language codes to 1-100, e.g. {"fr": 30}; {} clears'
                    )
            if "order" in changes and changes["order"] not in ORDER_MODES:
                raise ToolError("order must be 'shuffle' or 'source'")
            nsr = changes.get("new_songs_per_run")
            if nsr is not None and (not is_int(nsr) or not 1 <= nsr <= NEW_SONGS_MAX):
                raise ToolError(f"new_songs_per_run must be 1-{NEW_SONGS_MAX}")
            if "quarantine_playlist_id" in changes:
                changes["quarantine_playlist_id"] = await self._owned_playlist_id(
                    changes["quarantine_playlist_id"], "quarantine_playlist_id"
                )
            for key in ("quarantine_playlist_id", "pool_playlist_id"):
                pid = changes.get(key)
                if pid and self._store.is_run_playlist(pid):
                    raise ToolError(f"{key} is a dated rotation list; name a playlist of its own")
            q_pid = changes.get("quarantine_playlist_id", cfg["quarantine_playlist_id"])
            p_pid = changes.get("pool_playlist_id", cfg["pool_playlist_id"])
            if q_pid and q_pid == p_pid:
                raise ToolError("quarantine_playlist_id and pool_playlist_id must differ")
            if "exclusive" in changes and not isinstance(changes["exclusive"], bool):
                raise ToolError("exclusive must be true or false")
            if "lookahead_margin" in changes and changes["lookahead_margin"] < 0:
                raise ToolError("lookahead_margin must be 0 or more")
            for key in ("cap_3_4_pct", "cap_3_5_pct", "min_fresh_pct"):
                v = changes.get(key)
                if v is not None and (not is_int(v) or not 0 <= v <= 100):
                    raise ToolError(f"{key} must be 0-100")
            for key in ("exclude_periods", "rested_periods"):
                v = changes.get(key)
                if v is not None and (not is_int(v) or not 1 <= v <= GAP_PERIODS_MAX):
                    raise ToolError(f"{key} must be 1-{GAP_PERIODS_MAX}")
            if "retention_lists" in changes:
                rl = changes["retention_lists"]
                if not is_int(rl) or not 0 <= rl <= RETENTION_LISTS_MAX:
                    raise ToolError(
                        f"retention_lists must be 1-{RETENTION_LISTS_MAX}, "
                        "or 0 to go back to retention_days"
                    )
                changes["retention_lists"] = rl or None
            if "taste_brief" in changes:
                changes["taste_brief"] = self._text(
                    changes["taste_brief"], "taste_brief", TASTE_BRIEF_MAX
                )
                if not changes["taste_brief"]:
                    raise ToolError("taste_brief must not be empty")
            if "name_template" in changes:
                changes["name_template"] = self._validate_name_template(changes["name_template"])
            if "new_song_daily_until" in changes:
                self._date(cfg, str(changes["new_song_daily_until"]))
            merged = {**cfg, **changes}
            # Shape: one movement means no arc and per_movement is the whole list; otherwise the
            # movements must tile the list exactly.
            if merged["movements"] <= 1:
                if merged["per_movement"] != merged["track_count"]:
                    changes["per_movement"] = merged["per_movement"] = merged["track_count"]
            elif merged["movements"] * merged["per_movement"] != merged["track_count"]:
                raise ToolError(
                    f"movements x per_movement must equal track_count "
                    f"({merged['movements']} x {merged['per_movement']} != {merged['track_count']})"
                )
            if "weekend_skip_movements" in changes or (
                merged.get("weekend_skip_movements") and {"movements", "track_count"} & set(changes)
            ):
                changes["weekend_skip_movements"] = merged["weekend_skip_movements"] = (
                    self._validate_weekend(merged)
                )
            if (
                {"period_days", "retention_lists"} & set(changes)
                and "retention_days" not in changes
                and not merged["retention_lists"]
                and merged["retention_days"] < 2 * merged["period_days"]
            ):
                raise ToolError(
                    f"retention_days {merged['retention_days']} would unfollow the previous period's "
                    f"playlist at once; set it to at least {2 * merged['period_days']} in the same "
                    "call, or use retention_lists"
                )
            if {"exclude_periods", "rested_periods"} & set(changes) and (
                merged["rested_periods"] < merged["exclude_periods"] + 5
            ):
                raise ToolError(
                    f"rested_periods must be at least exclude_periods + 5 "
                    f"({merged['exclude_periods'] + 5}): R2 and R3 cap the three periods after "
                    "the rest window, and the period before rested is the next run's supply"
                )
            if "position_rules" in changes:
                changes["position_rules"] = self._validate_position_rules(
                    merged, rotation, changes["position_rules"]
                )
                merged["position_rules"] = changes["position_rules"]
            elif merged.get("position_rules") and {"movements", "track_count"} & set(changes):
                # the shape changed under existing rules: they must still fit it
                self._validate_position_rules(merged, rotation, merged["position_rules"])
            too_far = [
                r
                for r in merged.get("position_rules") or []
                if r["position"] > merged["track_count"]
            ]
            if too_far:
                raise ToolError(
                    f"position rule at slot {too_far[0]['position']} is beyond track_count "
                    f"{merged['track_count']}; change position_rules too"
                )
            if changes:
                stored = self._store.get_config(rotation) or {}
                stored.update(changes)
                self._store.put_config(rotation, stored)
                cfg.update(changes)
                log.info("rotation %s: config changed %s", rotation, sorted(changes))
            return {"rotation": rotation, "changed": sorted(changes), "config": cfg}


# --------------------------------------------------------------------------- process-wide holder

_SERVICE: RotationService | None = None


def get_service() -> RotationService:
    global _SERVICE
    if _SERVICE is None:
        _SERVICE = RotationService(get_store(), get_client())
    return _SERVICE
