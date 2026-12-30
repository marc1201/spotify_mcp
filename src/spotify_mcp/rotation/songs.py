"""Song identity across rotations, and the plays of each song. Pure Python, no I/O.

Two entries are the same song when they share a track id, an ISRC, or the normalized title plus
one artist: a remaster, a live take or a relinked id is one song, a cover by another artist is
another. The pool rows of all rotations define the songs, transitively. A track of a counted
hand-built list, or a probe (a track looked up for find_tracks), is matched onto one of them and
never joins two, so a duet on a hand-built list cannot merge two songs of the same title."""

from __future__ import annotations

import re
import unicodedata
from collections import defaultdict
from collections.abc import Callable, Iterable, Sequence
from typing import Any

Entry = dict[str, Any]


def norm_text(s: str) -> str:
    """A title or artist name reduced to plain lowercase words, without bracketed or ' - ' suffixes:
    remasters, live takes and feat. credits compare equal."""
    s = unicodedata.normalize("NFKD", s).encode("ascii", "ignore").decode().lower()
    s = re.sub(r"\s*[(\[].*?[)\]]", "", s)  # (feat. X), [Remastered]
    s = re.sub(r"\s+-\s+.*$", "", s)  # " - Remastered 2021", " - uncut"
    return re.sub(r"[^a-z0-9]+", " ", s).strip()


def norm_key(title: str, artist: str) -> str:
    """Normalized 'title|primary artist' so remasters, relinked ids and feat. credits still match."""
    return f"{norm_text(title)}|{norm_text(artist)}"


def _artists(e: Entry) -> set[str]:
    return {a for a in (norm_text(x) for x in e.get("artists") or []) if a}


def same_song(a: Entry, b: Entry) -> bool:
    """The same normalized title and one artist in common. A title or artist that normalizes to
    nothing (a script with no ASCII letters) never matches, so it cannot join unrelated songs."""
    title = norm_text(a.get("title") or "")
    return (
        bool(title) and title == norm_text(b.get("title") or "") and bool(_artists(a) & _artists(b))
    )


def song_groups(entries: Sequence[Entry]) -> list[int]:
    """A group number per entry (the smallest index in its group): entries joined by track id,
    ISRC or same_song, transitively."""
    parent = list(range(len(entries)))

    def find(i: int) -> int:
        while parent[i] != i:
            parent[i] = parent[parent[i]]
            i = parent[i]
        return i

    def join(i: int, j: int) -> None:
        a, b = find(i), find(j)
        if a != b:
            parent[max(a, b)] = min(a, b)

    first: dict[tuple[str, str], int] = {}
    by_title: dict[str, list[int]] = defaultdict(list)
    for i, e in enumerate(entries):
        for kind in ("track_id", "isrc"):
            value = e.get(kind)
            if value:
                j = first.setdefault((kind, value), i)
                if j != i:
                    join(j, i)
        title = norm_text(e.get("title") or "")
        if title:
            by_title[title].append(i)
    artists = [_artists(e) for e in entries]
    for members in by_title.values():
        for n, i in enumerate(members):
            for j in members[n + 1 :]:
                if find(i) != find(j) and artists[i] & artists[j]:
                    join(i, j)
    return [find(i) for i in range(len(entries))]


def _matcher(entries: Sequence[Entry], groups: Sequence[int]) -> Callable[[Entry], int | None]:
    """The group an outside entry belongs to: by track id, then ISRC, then the normalized title
    plus one artist, the first match in `entries` order; None when it matches none."""
    by_id: dict[str, int] = {}
    by_isrc: dict[str, int] = {}
    by_title: dict[str, list[tuple[int, set[str]]]] = defaultdict(list)
    for e, g in zip(entries, groups, strict=True):
        if e.get("track_id"):
            by_id.setdefault(e["track_id"], g)
        if e.get("isrc"):
            by_isrc.setdefault(e["isrc"], g)
        title = norm_text(e.get("title") or "")
        if title:
            by_title[title].append((g, _artists(e)))

    def find(x: Entry) -> int | None:
        for key, index in ((x.get("track_id"), by_id), (x.get("isrc"), by_isrc)):
            if key and key in index:
                return index[key]
        artists = _artists(x)
        title = norm_text(x.get("title") or "")
        return next((g for g, a in by_title.get(title, ()) if artists & a), None)

    return find


class Ledger:
    """Song groups over every pool, and the plays of each song.

    pool: rows of every rotation with rotation_id, track_id, isrc, title, artists, active.
    plays: one row per track on a rotation's dated list, with rotation_id, run_date, track_id.
    extra: tracks of counted hand-built lists, with playlist_name, play_date, track_id, isrc,
    title and artists; each counts as a play by "list <name>" of the pool song it matches.
    probes: tracks to look up, with track_id, isrc, title and artists. Dates are ISO strings,
    compared as such."""

    def __init__(
        self,
        pool: Iterable[Entry],
        plays: Iterable[Entry],
        extra: Iterable[Entry] = (),
        probes: Iterable[Entry] = (),
    ):
        pool = list(pool)
        groups = song_groups(pool)
        find = _matcher(pool, groups)
        self._row: dict[tuple[str, str], int] = {}
        self._pools: dict[int, dict[str, bool]] = defaultdict(dict)
        self._rows: dict[int, list[Entry]] = defaultdict(list)
        for r, g in zip(pool, groups, strict=False):
            self._row[(r["rotation_id"], r["track_id"])] = g
            self._pools[g][r["rotation_id"]] = self._pools[g].get(r["rotation_id"]) or bool(
                r["active"]
            )
            self._rows[g].append(r)
        self._plays: dict[int, list[tuple[str, str]]] = defaultdict(list)  # (date, played by)
        for p in plays:
            g = self._row.get((p["rotation_id"], p["track_id"]))
            if g is not None:
                self._plays[g].append((p["run_date"], p["rotation_id"]))
        for e in extra:
            song = find(e)
            if song is not None:
                self._plays[song].append((e["play_date"], f"list {e['playlist_name']}"))
        self._probes = [find(p) for p in probes]

    def group(self, rotation: str, track_id: str) -> int:
        """The song of a pool row (KeyError if there is no such row)."""
        return self._row[(rotation, track_id)]

    def probe(self, i: int) -> int | None:
        """The pool song of the i-th probe, or None when no pool holds it."""
        return self._probes[i]

    def songs(self) -> list[int]:
        """Every song with at least one pool row."""
        return sorted(self._rows)

    def rows(self, song: int | None) -> list[Entry]:
        """The song's pool rows, in every rotation."""
        return self._rows.get(song, [])

    def pools(self, song: int | None) -> dict[str, bool]:
        """rotation -> whether the song is active there, for every pool holding it."""
        return dict(self._pools.get(song, {}))

    def shared(self, song: int | None) -> bool:
        """Active in two or more pools."""
        return sum(self._pools.get(song, {}).values()) >= 2

    def plays(
        self, song: int | None, start: str, end: str, skip: tuple[str, str] | None = None
    ) -> list[tuple[str, str]]:
        """(date, played by) of the song's plays dated start..end inclusive, newest first. skip:
        (rotation, date) of a run whose plays do not count (the run being made again)."""
        return sorted(
            (p for p in self._plays.get(song, ()) if start <= p[0] <= end and (p[1], p[0]) != skip),
            reverse=True,
        )
