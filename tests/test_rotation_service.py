"""Service tests against a fake SpotifyClient that serves a 143-track catalog shaped like the six
Candlelight volumes and records every call. No network. The service gets an injectable clock so
real runs are tested on fixed dates."""

from __future__ import annotations

import asyncio
import collections
import datetime as dt
import random
import re

import pytest
from fastmcp.exceptions import ToolError

from spotify_mcp.client import RateLimitedError
from spotify_mcp.rotation import defaults
from spotify_mcp.rotation import service as service_module
from spotify_mcp.rotation.service import RotationService, engine_config, norm_key
from spotify_mcp.rotation.store import Store

ME = "marc1201"
START = dt.date(2026, 10, 19)
VOLS = [f"vol{v}" for v in range(1, 7)]


class Clock:
    def __init__(self, day: dt.date):
        self.day = day

    def __call__(self, tz):
        return dt.datetime.combine(self.day, dt.time(7, 0), tzinfo=tz)

    def advance(self, days: int = 1) -> str:
        self.day += dt.timedelta(days=days)
        return self.day.isoformat()


def track(i: int, artist: str, title: str | None = None, isrc: str | None = None) -> dict:
    return {
        "name": title or f"Song {i}",
        "id": f"t{i:03d}",
        "uri": f"spotify:track:t{i:03d}",
        "artists": [artist],
        "album": "Album",
        "duration_ms": 240000,
        "isrc": isrc or f"ISRC{i:05d}",
    }


class FakeClient:
    """The subset of SpotifyClient the service uses, with a mutable playlist state."""

    def __init__(self, playlists: dict[str, dict]):
        self.playlists = playlists  # id -> {name, owner_id, items: [track], description?}
        self.catalog = {t["id"]: t for p in playlists.values() for t in p["items"]}
        self.calls: list[tuple] = []
        self.fail_next_create = False
        self.fail_next_replace = False
        self.omit_owner_id = False
        self.lookups_left: int | None = None  # track lookups before a rate limit, None = never
        self.inflight = self.max_inflight = 0
        self._n = 0

    async def me(self):
        self.calls.append(("me",))
        return {"id": ME}

    async def my_playlists(self, limit=50, offset=0):
        self.calls.append(("my_playlists", offset))
        rows = [
            {
                "id": k,
                "name": v["name"],
                "owner_id": None if self.omit_owner_id else v["owner_id"],
                "description": v.get("description"),
            }
            for k, v in self.playlists.items()
        ]
        return rows[offset : offset + limit]

    async def playlist_items(self, playlist_id, limit=50, offset=0, market=None):
        self.calls.append(("playlist_items", playlist_id, offset))
        if playlist_id not in self.playlists:
            raise ToolError(f"Not found (404): {playlist_id}")
        items = [
            {"added_at": "2026-06-02T08:22:40Z", "item": t}
            for t in self.playlists[playlist_id]["items"]
        ]
        return items[offset : offset + limit]

    async def get_item(self, item_type, id_or_uri, market=None):
        self.calls.append(("get_item", id_or_uri, market))
        if self.lookups_left is not None:
            if not self.lookups_left:
                raise RateLimitedError("Spotify rate limit hit. Wait ~3600s and retry.", 3600)
            self.lookups_left -= 1
        self.inflight += 1
        self.max_inflight = max(self.max_inflight, self.inflight)
        await asyncio.sleep(0)  # let a concurrent caller in, were nothing to stop it
        self.inflight -= 1
        t = self.catalog.get(id_or_uri.split(":")[-1])
        if t is None:
            raise ToolError(f"Not found (404): {id_or_uri}")
        return dict(t)

    async def search(self, q, types, limit=10, market=None, offset=0):
        import re

        self.calls.append(("search", q, market))
        title, artist = re.fullmatch(r'track:"(.*)" artist:"(.*)"', q).groups()
        hits = [
            t
            for t in self.catalog.values()
            if title.lower() in t["name"].lower() and artist.lower() in t["artists"][0].lower()
        ]
        return {"tracks": [dict(t) for t in hits[:limit]]}

    async def create_playlist(self, name, public=False, collaborative=False, description=None):
        self.calls.append(("create_playlist", name, public, description))
        await asyncio.sleep(0)  # a real network call yields here: concurrent runs can interleave
        if self.fail_next_create:
            self.fail_next_create = False
            raise ToolError("Spotify error 503: boom")
        self._n += 1
        pid = f"PL{self._n}"
        # Like the real Spotify API for app-created playlists: the public flag is ignored.
        self.playlists[pid] = {
            "name": name,
            "owner_id": ME,
            "items": [],
            "public": True,
            "description": description,
        }
        return {"id": pid, "name": name, "uri": f"spotify:playlist:{pid}", "public": public}

    async def add_playlist_items(self, playlist_id, uris, position=None):
        self.calls.append(("add_playlist_items", playlist_id, list(uris)))
        self.playlists[playlist_id]["items"].extend(self.catalog[u.split(":")[-1]] for u in uris)
        return {"ok": True, "snapshot_id": "s"}

    async def remove_playlist_items(self, playlist_id, uris):
        self.calls.append(("remove_playlist_items", playlist_id, list(uris)))
        p = self.playlists[playlist_id]
        p["items"] = [t for t in p["items"] if t["uri"] not in set(uris)]
        return {"ok": True, "snapshot_id": "s"}

    async def replace_playlist_items(self, playlist_id, uris):
        self.calls.append(("replace_playlist_items", playlist_id, list(uris)))
        if self.fail_next_replace:
            self.fail_next_replace = False
            raise ToolError("Spotify error 503: boom")
        if playlist_id not in self.playlists:
            raise ToolError("Not found (404): playlist")
        self.playlists[playlist_id]["items"] = [self.catalog[u.split(":")[-1]] for u in uris]
        return {"ok": True, "snapshot_id": "s"}

    async def set_playlist_details(
        self, playlist_id, name=None, public=None, collaborative=None, description=None
    ):
        self.calls.append(("set_playlist_details", playlist_id, public, description))
        return {"ok": True}  # the public flag is ignored, as Spotify does

    async def get_playlist(self, playlist_id, market=None):
        self.calls.append(("get_playlist", playlist_id))
        p = self.playlists.get(playlist_id)
        if p is None:
            raise ToolError("Not found (404): playlist")
        return {
            "id": playlist_id,
            "name": p["name"],
            "owner_id": p["owner_id"],
            "public": p.get("public"),
            "tracks": len(p["items"]) + p.get("hidden", 0),  # hidden: items a read leaves out
        }

    async def unfollow_playlist(self, playlist_id):
        self.calls.append(("unfollow_playlist", playlist_id))
        if playlist_id not in self.playlists:
            raise ToolError("Not found (404): playlist")
        del self.playlists[playlist_id]
        return {"ok": True}

    def names(self, *methods):
        return [c for c in self.calls if c[0] in methods]

    def daily(self):
        return sorted(k for k, v in self.playlists.items() if "Daily" in v["name"])


def catalog() -> FakeClient:
    """Six volumes (vol 3 has 23 tracks) = 143 tracks, two other owned playlists, one followed
    playlist, plus a few catalog-only tracks that serve as new-song candidates."""
    r = random.Random(7)
    artists = (
        ["Sade"] * 15 + ["Cigarettes After Sex"] * 11 + ["Beach House"] * 6 + ["Portishead"] * 6
    )
    i = 0
    while len(artists) < 143:
        artists += [f"Artist {i}"] * r.choice([1, 2, 3, 4])
        i += 1
    artists = artists[:143]
    r.shuffle(artists)
    playlists, k = {}, 0
    for vol in range(1, 7):
        items = []
        for _pos in range(23 if vol == 3 else 24):
            k += 1
            items.append(track(k, artists[k - 1]))
        playlists[f"vol{vol}"] = {
            "name": f"Closer by Candlelight {vol}",
            "owner_id": ME,
            "items": items,
        }
    playlists["mood"] = {
        "name": "3 Mood - Weekend",
        "owner_id": ME,
        "items": [
            track(900, "Khruangbin", "Friday Morning"),
            track(901, "Al Green", "Simply Beautiful - Remastered"),
        ],
    }
    playlists["followed"] = {
        "name": "Someone else's",
        "owner_id": "other",
        "items": [track(950, "Other", "Elsewhere")],
    }
    fc = FakeClient(playlists)
    fc.catalog["t960"] = track(960, "Leon Bridges", "Beyond")  # free candidate
    fc.catalog["t961"] = track(
        961, "Al Green", "Simply Beautiful (2009 Remaster)", isrc="X"
    )  # = t901
    fc.catalog["t962"] = track(962, "Sade", "Cherish the Day")  # free candidate by a capped artist
    return fc


@pytest.fixture
def svc():
    client = catalog()
    clock = Clock(START)
    service = RotationService(Store(), client, now=clock)
    asyncio.run(service.seed("candlelight", VOLS))
    client.calls.clear()
    return service, client, clock


def run(coro):
    return asyncio.run(coro)


def test_norm_key_and_engine_config():
    assert norm_key("Pretty Wings - uncut", "Maxwell") == "pretty wings|maxwell"
    assert norm_key("Best Part (feat. H.E.R.)", "Daniel Caesar") == "best part|daniel caesar"
    assert norm_key("Céu", "Céu") == norm_key("Ceu", "ceu")
    assert (
        norm_key("Feel Like Makin' Love - 2026 Remaster", "Roberta Flack")
        == "feel like makin love|roberta flack"
    )
    assert engine_config(defaults.ROTATIONS["candlelight"]) == {
        "size": 24,
        "movements": 4,
        "per_movement": 6,
        "period_days": 1,
        "exclude_periods": 2,
        "rested_periods": 8,
        "cap_3_4": 4,
        "cap_3_5": 12,
        "min_fresh": 5,
        "artist_cap": 3,
        "lookahead_margin": 1,
        "vintage_before": None,
        "vintage_max": 1,
        "lang_max": {},
    }


def test_seed_imports_with_movements_and_skips_duplicates(svc):
    service, client, _ = svc
    pool = run(service.pool_list("candlelight", sort="movement"))
    assert len(pool) == 143
    assert {p["movement"] for p in pool} == {1, 2, 3, 4}
    assert sum(p["movement"] == 4 for p in pool) == 35  # 6 x 6, minus one: vol 3 has 23
    assert pool[0]["source"] == "Vol I"
    again = run(service.seed("candlelight", ["vol1"]))
    assert again["imported"] == 0 and len(again["skipped"]) == 24 and again["pool_size"] == 143
    assert run(service.config("candlelight"))["config"]["artist_cap"] == 3
    with pytest.raises(ToolError, match="actor"):
        run(service.seed("candlelight", ["vol1"], actor="Bad Actor!"))


def test_status_before_first_run(svc):
    service, _, _ = svc
    st = run(service.status("candlelight"))
    assert st["date"] == "2026-10-19"
    assert st["pool"] == {"active": 143, "inactive": 0}
    assert st["run_exists_today"] is False and st["last_run_date"] is None
    assert st["new_song_due"] is True  # below the floor, and in the daily period
    assert "Sade" in st["artists_at_cap"] and st["tracks_per_artist"]["Sade"] == 15
    assert st["play_count"] == {"min": 0, "max": 0, "spread": 0}
    assert "Closer by Candlelight" in st["taste_brief"]


def test_dry_run_is_deterministic_and_within_limits(svc):
    service, client, _ = svc
    a = run(service.generate("candlelight", "2026-11-30", dry_run=True))  # any date for a dry run
    b = run(service.generate("candlelight", "2026-11-30", dry_run=True))
    assert a["tracks"] == b["tracks"] and len(a["tracks"]) == 24
    assert [t["movement"] for t in a["tracks"]] == sorted(t["movement"] for t in a["tracks"])
    assert all(a["tracks"][i]["artist"] != a["tracks"][i + 1]["artist"] for i in range(23))
    r = a["rule_report"]
    assert r["R1_gap_1_2"] == 0 and r["R2_gap_3_4"]["value"] <= 4 and r["R3_gap_3_5"]["value"] <= 12
    assert r["R4_rested"]["value"] >= 5 and r["artist_max"] <= 3 and r["relaxations"] == []
    assert a["playlist_name"] == "1 Intimate - Closer by Candlelight - Daily 2026-11-30"
    assert len(a["description"]) <= 300 and a["description"].startswith("2026-11-30 | R2 ")
    assert not client.names("create_playlist", "add_playlist_items")
    assert run(service.status("candlelight", "2026-11-30"))["run_exists_today"] is False


def test_real_run_creates_playlist_reports_visibility_and_records(svc):
    service, client, _ = svc
    res = run(service.generate("candlelight"))
    assert res["date"] == "2026-10-19"
    assert res["playlist_id"] == "PL1" and res["playlist_url"].endswith("/PL1")
    create = client.names("create_playlist")[0]
    assert create[1] == res["playlist_name"] and create[2] is False
    assert client.names("add_playlist_items")[0][2] == [t["uri"] for t in res["tracks"]]
    assert client.names("set_playlist_details")[0][2] is False
    assert res["public"] is True  # Spotify ignored the flag; the result says so
    assert res["retention"] == {"removed": [], "errors": []}

    client.calls.clear()
    again = run(service.generate("candlelight"))
    assert again["existing"] is True and again["playlist_id"] == "PL1"
    assert [t["uri"] for t in again["tracks"]] == [t["uri"] for t in res["tracks"]]
    assert client.calls == []  # served from the store

    hist = run(service.history("candlelight", days=10**9))  # days is clamped, no overflow
    assert len(hist) == 1 and len(hist[0]["tracks"]) == 24 and hist[0]["playlist_id"] == "PL1"
    st = run(service.status("candlelight"))
    assert st["run_exists_today"] is True and st["play_count"]["max"] == 1


def test_real_runs_are_for_today_unless_forced(svc):
    service, client, clock = svc
    with pytest.raises(ToolError, match="real runs are for today"):
        run(service.generate("candlelight", "2026-10-20"))
    with pytest.raises(ToolError, match="in the past"):
        run(service.generate("candlelight", "2026-10-18"))
    past = run(service.generate("candlelight", "2026-10-18", force=True))
    assert past["date"] == "2026-10-18" and client.daily() == ["PL1"]
    clock.advance()
    today = run(service.generate("candlelight"))
    assert today["date"] == "2026-10-20" and client.daily() == ["PL1", "PL2"]


def test_next_day_excludes_yesterday_and_force_replaces(svc):
    service, client, clock = svc
    d1 = run(service.generate("candlelight"))
    clock.advance()
    d2 = run(service.generate("candlelight"))
    assert not {t["uri"] for t in d1["tracks"]} & {t["uri"] for t in d2["tracks"]}
    client.calls.clear()
    forced = run(service.generate("candlelight", force=True))
    assert forced["playlist_id"] == d2["playlist_id"] and forced["refilled"] is True
    assert client.names("create_playlist", "unfollow_playlist") == []
    uris = [t["uri"] for t in forced["tracks"]]
    assert client.names("replace_playlist_items") == [
        ("replace_playlist_items", d2["playlist_id"], uris)
    ]
    assert uris == [t["uri"] for t in d2["tracks"]]  # same seed, same pool
    hist = run(service.history("candlelight"))
    assert [h["playlist_id"] for h in hist] == [forced["playlist_id"], d1["playlist_id"]]

    del client.playlists[d2["playlist_id"]]  # deleted in the app: a forced run makes a new one
    again = run(service.generate("candlelight", force=True))
    assert again["playlist_id"] not in (d1["playlist_id"], d2["playlist_id"])
    assert again["refilled"] is False and again["playlist_id"] in client.playlists


def test_force_keeps_history_when_spotify_fails(svc):
    service, client, _ = svc
    first = run(service.generate("candlelight"))
    client.fail_next_replace = True  # the refill fails, and so does the fallback
    client.fail_next_create = True
    with pytest.raises(ToolError, match="503"):
        run(service.generate("candlelight", force=True))
    assert run(service.generate("candlelight"))["playlist_id"] == first["playlist_id"]
    assert first["playlist_id"] in client.playlists
    assert len(run(service.history("candlelight"))) == 1


def test_retention_keeps_seven_dated_playlists(svc):
    service, client, clock = svc
    run(service.generate("candlelight"))
    for _ in range(7):  # eight days in total
        clock.advance()
        run(service.generate("candlelight"))
    assert len(client.daily()) == 7
    assert client.names("unfollow_playlist") == [("unfollow_playlist", "PL1")]
    assert all(v in client.playlists for v in VOLS + ["mood", "followed"])
    assert run(service.history("candlelight", days=400))[-1]["playlist_removed"] is True


def test_orphan_cleanup_only_touches_our_own_playlists(svc):
    service, client, _ = svc
    name = "1 Intimate - Closer by Candlelight - Daily 2026-10-19"
    client.playlists["orphan"] = {
        "name": name,
        "owner_id": ME,
        "items": [],
        "description": "2026-10-19 | R2 4/4 | R3 ...",
    }
    client.playlists["decoy"] = {
        "name": name,
        "owner_id": ME,
        "items": [],
        "description": "Marc's own list",
    }
    client.playlists["theirs"] = {
        "name": name,
        "owner_id": "other",
        "items": [],
        "description": "2026-10-19 | R2 ",
    }
    res = run(service.generate("candlelight"))
    assert res["playlist_id"] == "PL1"
    assert client.names("unfollow_playlist") == [("unfollow_playlist", "orphan")]
    assert (
        "orphan" not in client.playlists
        and "decoy" in client.playlists
        and "theirs" in client.playlists
    )


def test_missing_owner_ids_fail_closed(svc):
    service, client, _ = svc
    client.omit_owner_id = True
    with pytest.raises(ToolError, match="owner ids"):
        run(service.library_check(["t960"]))
    with pytest.raises(ToolError, match="owner ids"):
        run(service.pool_add("candlelight", "t960", 2, "x"))
    assert "t960" not in {p["uri"].split(":")[-1] for p in run(service.pool_list("candlelight"))}


def test_library_check_matches_owned_playlists_and_pool(svc):
    service, client, _ = svc
    res = run(service.library_check(["spotify:track:t001", "t961", "spotify:track:t960"]))
    pool_track, remaster, free = res["tracks"]
    assert pool_track["in_pool"] is True and pool_track["pool_match"]["source"] == "Vol I"
    assert [p["playlist_name"] for p in pool_track["playlists"]] == ["Closer by Candlelight 1"]
    assert remaster["in_pool"] is False
    assert [(p["playlist_name"], p["matched"]) for p in remaster["playlists"]] == [
        ("3 Mood - Weekend", "title")
    ]
    assert free["in_pool"] is False and free["playlists"] == []
    assert res["index_refreshed_at"]
    assert len(client.names("playlist_items")) == 7  # six volumes + mood, never the followed one
    client.calls.clear()
    run(service.library_check(["t960"]))
    assert not client.names("playlist_items")  # index is fresh, no rescan
    with pytest.raises(ToolError, match="at most 25"):
        run(service.library_check(["t960"] * 26))
    with pytest.raises(ToolError, match="at least one"):
        run(service.library_check([]))


def test_pool_add_validates_and_starts_at_lowest_count(svc):
    service, client, clock = svc
    with pytest.raises(ToolError, match="movement"):
        run(service.pool_add("candlelight", "t960", 5, "warm low voice"))
    with pytest.raises(ToolError, match="note"):
        run(service.pool_add("candlelight", "t960", 2, "  "))
    with pytest.raises(ToolError, match="at most 300"):
        run(service.pool_add("candlelight", "t960", 2, "x" * 301))
    with pytest.raises(ToolError, match="actor"):
        run(service.pool_add("candlelight", "t960", 2, "fits", actor="line\nbreak"))
    with pytest.raises(ToolError, match="already in the pool"):
        run(service.pool_add("candlelight", "t001", 2, "x"))
    with pytest.raises(ToolError, match="3 Mood - Weekend"):
        run(service.pool_add("candlelight", "t961", 2, "x"))
    with pytest.raises(ToolError, match="Not found"):
        run(service.pool_add("candlelight", "t999", 2, "x"))
    run(service.generate("candlelight"))  # some tracks now have count 1
    added = run(
        service.pool_add("candlelight", "t960", 2, "warm low voice", actor="scheduled-task")
    )
    assert (
        added["source"] == "new" and added["play_count"] == 0 and added["debut_on"] == "2026-10-19"
    )
    assert (
        run(service.pool_add("candlelight", "t961", 2, "x", allow_owned=True))["title_key"]
        == "simply beautiful|al green"
    )
    st = run(service.status("candlelight"))
    assert st["new_song_due"] is False and st["new_song_reason"].startswith(
        "2 new song(s) already added"
    )
    assert st["days_since_last_new"] == 0
    clock.advance()
    assert run(service.status("candlelight"))["days_since_last_new"] == 1


def test_debut_plays_today_and_deactivated_never_plays(svc):
    service, client, _ = svc
    run(service.pool_add("candlelight", "t960", 3, "fits"))
    res = run(service.generate("candlelight", dry_run=True))
    debut = [t for t in res["tracks"] if t["bucket"] == "debut"]
    assert [t["uri"] for t in debut] == ["spotify:track:t960"] and debut[0]["movement"] == 3
    assert "New today: Leon Bridges - Beyond" in res["description"]
    off = run(
        service.pool_set_active("candlelight", "spotify:track:t960", False, reason="too airy")
    )
    assert off["active"] is False and off["changed"] is True
    assert run(service.pool_set_active("candlelight", "t960", False))["changed"] is False
    res2 = run(service.generate("candlelight", dry_run=True))
    assert "spotify:track:t960" not in {t["uri"] for t in res2["tracks"]}
    assert run(service.status("candlelight"))["pool"]["inactive"] == 1
    assert len(run(service.pool_list("candlelight", active_only=False))) == 144
    with pytest.raises(ToolError, match="not in the candlelight pool"):
        run(service.pool_set_active("candlelight", "t999", True))
    with pytest.raises(ToolError, match="invalid Spotify id"):
        run(service.pool_set_active("candlelight", "../x", True))


def test_new_song_schedule(svc):
    service, _, _ = svc
    cfg = run(service.config("candlelight"))["config"]
    due = RotationService._new_songs_due
    d = dt.date
    assert due(cfg, d(2026, 12, 31), 150, None, 0) == (1, "new songs every day until 2026-12-31")
    assert due(cfg, d(2026, 12, 31), 150, "2026-12-31", 1)[0] == 0
    assert due(cfg, d(2027, 1, 5), 150, "2027-01-01", 0)[0] == 0  # 4 days: not yet
    assert due(cfg, d(2027, 1, 7), 150, "2027-01-01", 0)[0] == 1  # 6 days: due
    assert due(cfg, d(2027, 1, 5), 140, "2027-01-01", 0) == (
        1,
        "active pool 140 is below the floor of 144",
    )
    assert due(cfg, d(2027, 1, 5), 150, None, 0) == (1, "no new song yet")
    two = {**cfg, "new_songs_per_run": 2}
    assert due(two, d(2026, 12, 31), 150, None, 0)[0] == 2
    assert due(two, d(2026, 12, 31), 150, "2026-12-31", 1) == (1, "1 of 2 new songs added today")
    assert due(two, d(2026, 12, 31), 150, "2026-12-31", 2)[0] == 0


def test_config_updates_and_validation(svc):
    service, _, _ = svc
    with pytest.raises(ToolError, match="positive"):
        run(service.config("candlelight", artist_cap=0))
    for bad in ("no date", "{date:>999999999}", "{date} {date}", "{date}", "x" * 95 + "{date}"):
        with pytest.raises(ToolError, match="name_template"):
            run(service.config("candlelight", name_template=bad))
    with pytest.raises(ToolError, match="YYYY-MM-DD"):
        run(service.config("candlelight", new_song_daily_until="soon"))
    with pytest.raises(ToolError, match="at most 4000"):
        run(service.config("candlelight", taste_brief="x" * 4001))
    res = run(
        service.config(
            "candlelight",
            artist_cap=2,
            taste_brief="Only Sade.",
            name_template="Daily {date} (test)",
        )
    )
    assert res["changed"] == ["artist_cap", "name_template", "taste_brief"]
    again = run(service.config("candlelight"))["config"]
    assert (
        again["artist_cap"] == 2
        and again["taste_brief"] == "Only Sade."
        and again["retention_days"] == 7
    )
    assert run(service.status("candlelight"))["taste_brief"] == "Only Sade."
    dry = run(service.generate("candlelight", dry_run=True))
    assert (
        dry["rule_report"]["artist_max"] <= 2 and dry["playlist_name"] == "Daily 2026-10-19 (test)"
    )


def test_unknown_rotation_points_to_seed_and_seed_creates_it():
    service = RotationService(Store(), catalog(), now=Clock(START))
    with pytest.raises(ToolError, match="rotation_seed"):
        run(service.status("gute-nacht"))
    seeded = run(service.seed("gute-nacht", ["mood"]))
    assert seeded["imported"] == 2
    cfg = run(service.config("gute-nacht"))["config"]
    assert cfg["name_template"] == "gute-nacht {date}" and cfg["taste_brief"] == ""
    assert cfg["track_count"] == 24 and cfg["position_rules"] == []
    assert run(service.status("gute-nacht"))["pool"] == {"active": 2, "inactive": 0}
    renamed = run(service.config("gute-nacht", name_template="Gute Nacht {dd}.{mm}."))
    assert renamed["config"]["name_template"] == "Gute Nacht {dd}.{mm}."


def test_position_rules_and_date_format(svc):
    service, client, _ = svc
    with pytest.raises(ToolError, match="no pool track"):
        run(service.config("candlelight", position_rules=[{"position": 1, "artist": "Nobody"}]))
    with pytest.raises(ToolError, match="position must be"):
        run(service.config("candlelight", position_rules=[{"position": 0, "artist": "Sade"}]))
    with pytest.raises(ToolError, match="twice"):
        run(
            service.config(
                "candlelight",
                position_rules=[
                    {"position": "first", "artist": "Sade"},
                    {"position": 1, "artist": "Sade"},
                ],
            )
        )
    with pytest.raises(ToolError, match="needs position"):
        run(service.config("candlelight", position_rules=[{"artist": "Sade"}]))
    with pytest.raises(ToolError, match="movements must be"):
        run(
            service.config(
                "candlelight", position_rules=[{"position": 1, "artist": "Sade", "movements": [0]}]
            )
        )
    with pytest.raises(ToolError, match="name_template"):
        run(service.config("candlelight", name_template="Daily"))
    res = run(
        service.config(
            "candlelight",
            position_rules=[
                {"position": "last", "artist": "sade", "movements": [4, 3]},
                {"position": "first", "artist": "Sade", "movements": [1, 2]},
            ],
            name_template="1 Intimate - Candlelight {dd}.{mm}.",
        )
    )
    assert res["config"]["position_rules"] == [
        {"position": 1, "artist": "Sade", "movements": [1, 2]},
        {"position": 24, "artist": "Sade", "movements": [3, 4]},
    ]
    dry = run(service.generate("candlelight", dry_run=True))
    assert dry["playlist_name"] == "1 Intimate - Candlelight 19.10."
    assert dry["tracks"][0]["artist"] == "Sade" and dry["tracks"][-1]["artist"] == "Sade"
    assert dry["tracks"][1]["artist"] != "Sade" and dry["tracks"][-2]["artist"] != "Sade"
    assert dry["rule_report"]["artist_max"] <= 3 and dry["relaxations"] == []
    pr = dry["rule_report"]["position_rules"]
    assert [(r["position"], r["met"]) for r in pr] == [(1, True), (24, True)]
    assert pr[0]["from_movement"] in (1, 2) and pr[1]["from_movement"] in (3, 4)
    real = run(service.generate("candlelight"))
    assert client.names("create_playlist")[0][1] == "1 Intimate - Candlelight 19.10."
    assert real["tracks"][0]["artist"] == "Sade" and real["tracks"][-1]["artist"] == "Sade"
    for template, expected in (
        ("Candlelight {date}", "Candlelight 2026-10-19"),
        ("Candlelight {date:%d.%m.}", "Candlelight 19.10."),
        ("CL {yyyy}-{mm}-{dd} {yy}", "CL 2026-10-19 26"),
    ):
        run(service.config("candlelight", name_template=template))
        assert run(service.generate("candlelight", dry_run=True))["playlist_name"] == expected
    cleared = run(service.config("candlelight", position_rules=[]))
    assert cleared["changed"] == ["position_rules"] and cleared["config"]["position_rules"] == []
    assert (
        "position_rules"
        not in run(service.generate("candlelight", "2026-12-01", dry_run=True))["rule_report"]
    )


def add_wehmut(client, n=69):
    """A 69-track owned playlist with a wide artist spread, only in the catalog on demand."""
    items = [track(2000 + i, f"W-Artist {i % 23}", f"Wehmut {i}") for i in range(1, n + 1)]
    client.playlists["wehmut"] = {
        "name": "4 Collection - Deutsche Wehmut",
        "owner_id": ME,
        "items": items,
    }
    client.catalog.update({t["id"]: t for t in items})


def test_enrich_runs_one_pass_at_a_time_and_stops_on_a_rate_limit(svc, monkeypatch):
    service, client, _ = svc
    monkeypatch.setattr(service_module, "ENRICH_PAUSE_S", 0)
    add_wehmut(client)
    run(service.seed("wehmut", ["wehmut"]))
    for rotation in ("candlelight", "wehmut"):
        for p in service._pool_view(rotation, before=None, active_only=True)[:6]:
            service._store.update_pool_track(rotation, p["track_id"], {"release_year": None})

    async def both():
        return await asyncio.gather(
            service.pool_enrich("candlelight"), service.pool_enrich("wehmut")
        )

    assert [r["left"] for r in run(both())] == [0, 0]
    assert client.max_inflight == 1  # the second pass waited for the first

    for p in service._pool_view("candlelight", before=None, active_only=True)[:6]:
        service._store.update_pool_track("candlelight", p["track_id"], {"release_year": None})
    client.lookups_left = 2
    out = run(service.pool_enrich("candlelight"))
    assert out["filled"] + out["unknown"] == 2 and out["left"] == 4
    assert out["rate_limited"]["retry_after_s"] == 3600
    assert out["rate_limited"]["until"] == "2026-10-19 08:00 WEST"  # 07:00 Lisbon + 1 h
    assert service._rate_limited({"timezone": "UTC"}, float("nan"))["retry_after_s"] == 7 * 86400


def test_order_varies_daily_and_the_opener_rotates(svc):
    service, _, clock = svc
    dry = run(service.generate("candlelight", dry_run=True))
    real = run(service.generate("candlelight"))
    assert [t["track_id"] for t in dry["tracks"]] == [t["track_id"] for t in real["tracks"]]
    openers = [real["tracks"][0]["artist"]]
    for _ in range(13):
        clock.advance()
        openers.append(run(service.generate("candlelight"))["tracks"][0]["artist"])
    for i, artist in enumerate(openers):  # nobody opens again within the next 7 runs
        assert artist not in openers[i + 1 : i + 1 + service_module.OPENER_RUNS], openers

    clock.advance()
    shuffled = run(service.generate("candlelight", dry_run=True))["tracks"]
    run(service.config("candlelight", order="source"))
    source = run(service.generate("candlelight", dry_run=True))["tracks"]
    assert sorted(t["track_id"] for t in source) == sorted(t["track_id"] for t in shuffled)
    assert [t["track_id"] for t in source] != [t["track_id"] for t in shuffled]
    with pytest.raises(ToolError, match="order must be"):
        run(service.config("candlelight", order="random"))
    assert service_module.opener_position({"track_count": 24, "position_rules": []}) == 1
    rules = [{"position": 1}, {"position": 2}, {"position": 24}]
    assert service_module.opener_position({"track_count": 24, "position_rules": rules}) == 3


def test_seed_spreads_movements_evenly(svc):
    service, client, _ = svc
    add_wehmut(client)
    res = run(service.seed("wehmut", ["wehmut"]))
    assert res["imported"] == 69 and res["by_movement"] == {1: 18, 2: 17, 3: 17, 4: 17}
    run(service.config("wehmut", movements=1))
    with pytest.raises(ToolError, match="pass confirm='wehmut'"):
        run(service.seed("wehmut", ["wehmut"], reset=True))
    with pytest.raises(ToolError, match="Not found"):
        run(service.seed("wehmut", ["wehmut", "nope"], reset=True, confirm="wehmut"))
    assert run(service.status("wehmut"))["pool"]["active"] == 69  # nothing was wiped
    res = run(service.seed("wehmut", ["wehmut"], reset=True, confirm="wehmut"))
    assert res["reset"]["pool"] == 69 and res["by_movement"] == {1: 69} and res["snapshot"] is None
    with pytest.raises(ToolError, match="rotation must be"):
        run(service.seed("Bad Name!", ["wehmut"]))
    with pytest.raises(ToolError, match="at least one playlist"):
        run(service.seed("wehmut", []))


def test_weekly_single_movement_rotation(svc):
    service, client, clock = svc
    add_wehmut(client)
    run(service.seed("wehmut", ["wehmut"]))
    with pytest.raises(ToolError, match="must equal track_count"):
        run(service.config("wehmut", track_count=12))
    cfg = run(
        service.config(
            "wehmut",
            track_count=12,
            movements=1,
            period_days=7,
            retention_days=21,
            pool_floor=1,
            name_template="Wehmut {dd}.{mm}.",
            new_song_daily_until="2020-01-01",
        )
    )["config"]
    assert cfg["per_movement"] == 12 and cfg["period_days"] == 7
    weeks = []
    for _ in range(4):
        res = run(service.generate("wehmut"))
        weeks.append({t["uri"] for t in res["tracks"]})
        assert len(res["tracks"]) == 12 and {t["movement"] for t in res["tracks"]} == {1}
        assert res["rule_report"]["period_days"] == 7 and res["rule_report"]["R1_gap_1_2"] == 0
        clock.advance(7)
    assert not (weeks[0] & weeks[1]) and not (weeks[1] & weeks[2]) and not (weeks[0] & weeks[2])
    gaps = {t["gap"] for t in run(service.generate("wehmut", dry_run=True))["tracks"] if t["gap"]}
    assert gaps <= {3, 4}  # week-1 tracks are 3-4 periods old by now, never 1 or 2
    assert run(service.history("wehmut", days=60))[0]["playlist_name"].startswith("Wehmut ")
    # retention counts days: after four weekly runs with 21 days retention, week 1 is gone
    assert client.names("unfollow_playlist") == [("unfollow_playlist", "PL1")]


def test_pool_update_delete_and_reset(svc):
    service, client, _ = svc
    with pytest.raises(ToolError, match="movement must be"):
        run(service.pool_update("candlelight", "t001", movement=9))
    upd = run(
        service.pool_update("candlelight", "spotify:track:t001", movement=3, note="deep heat now")
    )
    assert (
        upd["changed"] == ["movement", "note"]
        and upd["movement"] == 3
        and upd["note"] == "deep heat now"
    )
    assert run(service.pool_update("candlelight", "t001"))["changed"] == []
    with pytest.raises(ToolError, match="not in the candlelight pool"):
        run(service.pool_update("candlelight", "t999", note="x"))
    run(service.generate("candlelight"))
    first = run(service.delete("candlelight"))
    assert first["deleted"] is False and first["confirm"] == "candlelight:143:1"
    with pytest.raises(ToolError, match="does not match"):
        run(service.delete("candlelight", confirm="candlelight"))
    with pytest.raises(ToolError, match="does not exist"):
        run(service.delete("nope", confirm="nope:0:0"))
    res = run(service.delete("candlelight", confirm=first["confirm"]))
    assert res["deleted"] is True and res["rows"]["pool"] == 143 and res["rows"]["daily_runs"] == 1
    assert client.daily() == ["PL1"]  # Spotify untouched
    with pytest.raises(ToolError, match="rotation_seed"):
        run(service.status("candlelight"))


def test_pool_replace_swaps_the_recording_and_keeps_the_history(svc):
    service, client, clock = svc
    client.playlists["quar"] = {"name": "Quarantine", "owner_id": ME, "items": [], "public": False}
    client.playlists["poolpl"] = {"name": "4 Collection - Candlelight", "owner_id": ME, "items": []}
    run(service.config("candlelight", quarantine_playlist_id="quar", pool_playlist_id="poolpl"))
    d1 = run(service.generate("candlelight"))
    old, other = d1["tracks"][0], d1["tracks"][1]
    run(service.pool_update("candlelight", old["uri"], note="the studio take", lang="de"))
    live = {
        **client.catalog[old["track_id"]],
        "id": "t970",
        "uri": "spotify:track:t970",
        "name": f"{old['title']} - Live",
        "isrc": "LIVE70",
        "release_date": "1971-03",
    }
    client.catalog["t970"] = live
    client.catalog["t971"] = {
        **live,
        "id": "t971",
        "uri": "spotify:track:t971",
        "is_playable": False,
    }
    before = next(r for r in run(service.pool_list("candlelight")) if r["uri"] == old["uri"])

    with pytest.raises(ToolError, match="already in the pool as"):
        run(service.pool_replace("candlelight", old["uri"], other["uri"]))
    with pytest.raises(ToolError, match="is not a recording of"):
        run(service.pool_replace("candlelight", old["uri"], "t960"))
    with pytest.raises(ToolError, match="not playable"):
        run(service.pool_replace("candlelight", old["uri"], "t971"))
    with pytest.raises(ToolError, match="already the recording"):
        run(service.pool_replace("candlelight", old["uri"], old["uri"]))
    with pytest.raises(ToolError, match="not in the candlelight pool"):
        run(service.pool_replace("candlelight", "t970", old["uri"]))

    res = run(service.pool_replace("candlelight", old["uri"], "t970", reason="the live take"))
    assert res["uri"] == "spotify:track:t970" and res["release_year"] == 1971
    assert res["replaced"]["uri"] == old["uri"] and res["pool_playlist"] == "replaced"
    pool = run(service.pool_list("candlelight", active_only=False))
    after = next(r for r in pool if r["uri"] == "spotify:track:t970")
    for k in ("play_count", "last_played", "movement", "note", "source", "active"):
        assert after[k] == before[k], k
    assert old["uri"] not in {r["uri"] for r in pool}
    assert service._store.pool_track("candlelight", "t970")["lang"] == "de"
    events = service._store._db.execute(
        "SELECT event FROM pool_events WHERE track_id='t970'"
    ).fetchall()
    assert {"added", "updated", "replaced"} <= {e[0] for e in events}
    assert [t["uri"] for t in client.playlists["poolpl"]["items"]] == ["spotify:track:t970"]
    assert run(service.history("candlelight"))[0]["tracks"][0]["uri"] == "spotify:track:t970"
    assert f"id:{old['track_id']}" in service._live_index("other")  # exclusivity sees the old one

    # The dated list still holds the studio take, or the live one once swapped there by hand:
    # either way the song is present and nothing is quarantined.
    clock.advance()
    listed = client.playlists[d1["playlist_id"]]
    for _ in range(2):
        dry = run(service.generate("candlelight", dry_run=True))
        assert not [h for h in dry["held_back"] if h["reason"].endswith("quarantined")]
        listed["items"] = [live if t["uri"] == old["uri"] else t for t in listed["items"]]
    # Removed in the app, it is quarantined as the recording it now is.
    listed["items"] = [t for t in listed["items"] if t["uri"] != "spotify:track:t970"]
    real = run(service.generate("candlelight"))
    assert [q["uri"] for q in real["quarantined"]["tracks"]] == ["spotify:track:t970"]


def test_gap_rules_are_configurable(svc):
    service, _, clock = svc
    for bad, match in (
        ({"cap_3_4_pct": 101}, "cap_3_4_pct must be 0-100"),
        ({"min_fresh_pct": -1}, "min_fresh_pct must be 0-100"),
        ({"exclude_periods": 0}, "exclude_periods must be 1-52"),
        ({"rested_periods": 6}, r"at least exclude_periods \+ 5 \(7\)"),
        ({"exclude_periods": 4}, r"at least exclude_periods \+ 5 \(9\)"),
    ):
        with pytest.raises(ToolError, match=match):
            run(service.config("candlelight", **bad))
    cfg = run(
        service.config(
            "candlelight", exclude_periods=3, rested_periods=9, cap_3_4_pct=10, min_fresh_pct=25
        )
    )["config"]
    assert [cfg[k] for k in ("exclude_periods", "rested_periods", "cap_3_4_pct")] == [3, 9, 10]
    days = [run(service.generate("candlelight"))]
    rep = days[0]["rule_report"]
    assert (rep["exclude_periods"], rep["rested_periods"]) == (3, 9)
    assert rep["R2_gap_3_4"]["max"] == 2 and rep["R4_rested"]["min"] == 6  # 10% and 25% of 24
    clock.advance()
    days.append(run(service.generate("candlelight")))
    # R1 spans three periods: a song from day 2 may not be pinned on day 5 (gap 3)
    day_5 = (clock.day + dt.timedelta(days=3)).isoformat()
    pin = [{"position": 1, "uri": days[1]["tracks"][0]["uri"]}]
    with pytest.raises(ToolError, match="no repeat within 3 periods"):
        run(service.generate("candlelight", day_5, dry_run=True, pin=pin))


def test_retention_by_count_keeps_the_newest_lists(svc):
    service, client, clock = svc
    with pytest.raises(ToolError, match="retention_lists must be 1-60"):
        run(service.config("candlelight", retention_lists=61))
    days = [run(service.generate("candlelight"))]
    for _ in range(3):
        clock.advance()
        days.append(run(service.generate("candlelight")))
    run(service.config("candlelight", retention_lists=2))
    clock.advance()
    days.append(run(service.generate("candlelight")))
    # The newest two lists stay, though retention_days (7) would keep all five.
    assert client.daily() == sorted(d["playlist_id"] for d in days[-2:])
    assert [c[1] for c in client.names("unfollow_playlist")] == [d["playlist_id"] for d in days[:3]]
    run(service.config("candlelight", period_days=7))  # no days check while counting lists
    with pytest.raises(ToolError, match="would unfollow the previous period"):
        run(service.config("candlelight", retention_lists=0))
    cleared = run(service.config("candlelight", retention_lists=0, retention_days=14))["config"]
    assert cleared["retention_lists"] is None


SHARED = {f"t{i:03d}" for i in range(1, 13)}  # the Candlelight songs that Wake-Up holds too


def add_wakeup(service, client, own: int = 60, track_count: int = 10) -> None:
    """A second rotation sharing 12 Candlelight songs by id and one (Song 30) by another id."""
    alias = {**client.catalog["t030"], "id": "t4999", "uri": "spotify:track:t4999", "isrc": "A30"}
    mine = [track(4000 + i, f"Wake Artist {i % 20}", f"Morning {i}") for i in range(own)]
    items = [client.catalog[t] for t in sorted(SHARED)] + [alias] + mine
    client.playlists["wake"] = {"name": "Wake-Up seed", "owner_id": ME, "items": items}
    client.catalog.update({t["id"]: t for t in [alias, *mine]})
    run(service.seed("wakeup", ["wake"]))
    run(
        service.config(
            "wakeup",
            track_count=track_count,
            movements=1,
            pool_floor=1,
            new_song_daily_until="2020-01-01",
        )
    )


def test_global_rest_holds_shared_songs_across_rotations(svc, monkeypatch):
    service, client, clock = svc
    add_wakeup(service, client)

    def never(*_a, **_k):
        raise AssertionError("a run read the plays of other rotations with the rest off")

    with monkeypatch.context() as m:  # off means off: the picking never sees the ledger
        m.setattr(service, "_ledger", never)
        off = run(service.generate("wakeup", dry_run=True))
    assert "global_rest" not in off["rule_report"]
    assert run(service.global_config())["config"] == {"global_rest_days": 0}
    with pytest.raises(ToolError, match="global_rest_days must be 0-60"):
        run(service.global_config(global_rest_days=61))
    assert run(service.global_config(global_rest_days=9))["changed"] == ["global_rest_days"]
    led = service._ledger(clock.day, 30)
    assert led.group("wakeup", "t4999") == led.group("candlelight", "t030")  # another track id

    pins = [{"position": i, "uri": f"spotify:track:t00{i}"} for i in (1, 2)]
    c1 = run(service.generate("candlelight", pin=pins))
    played = [t for t in c1["tracks"] if t["track_id"] in SHARED]
    free = next(t for t in sorted(SHARED) if t not in {p["track_id"] for p in played})
    w1 = run(service.generate("wakeup", pin=[{"position": 1, "uri": free}]))
    why = {h["uri"]: h["reason"] for h in w1["held_back"]}
    assert all(why[t["uri"]] == f"global rest: candlelight {START}" for t in played)
    rest_reasons = [r for r in why.values() if "global" in r]
    assert rest_reasons and all(  # never "on the ...": the scheduled tasks print those
        re.fullmatch(r"global rest: \S+ \d{4}-\d\d-\d\d", r) for r in rest_reasons
    )
    assert not {t["uri"] for t in played} & {t["uri"] for t in w1["tracks"]}
    assert w1["rule_report"]["global_rest"] == {"days": 9, "held": len(played), "max_count_30d": 1}

    clock.advance()  # Candlelight rests its own shared songs too, and Wake-Up's
    rows = "SELECT COUNT(*) FROM daily_tracks"
    before = service._store._db.execute(rows).fetchone()[0]
    c2 = run(service.generate("candlelight", dry_run=True))
    assert service._store._db.execute(rows).fetchone()[0] == before  # a dry run writes nothing
    why = {h["uri"]: h["reason"] for h in c2["held_back"]}
    w1_shared = [t for t in w1["tracks"] if t["track_id"] in SHARED]
    assert w1_shared and all(why[t["uri"]] == f"global rest: wakeup {START}" for t in w1_shared)
    assert all(why[t["uri"]] == f"global rest: candlelight {START}" for t in played)
    real = run(service.generate("candlelight"))
    assert [t["track_id"] for t in real["tracks"]] == [t["track_id"] for t in c2["tracks"]]

    # An explicit pin plays during the rest and is reported.
    pin = [{"position": 1, "uri": played[0]["uri"]}]
    pinned = run(service.generate("wakeup", dry_run=True, pin=pin))
    assert pinned["tracks"][0]["uri"] == played[0]["uri"]
    assert pinned["rule_report"]["global_rest"]["pinned"] == [played[0]["title"]]

    # A forced run neither holds back its own list nor counts twice.
    before = service._store._db.execute(rows).fetchone()[0]
    w2 = run(service.generate("wakeup"))
    again = run(service.generate("wakeup", force=True))
    assert [t["track_id"] for t in again["tracks"]] == [t["track_id"] for t in w2["tracks"]]
    assert service._store._db.execute(rows).fetchone()[0] == before + len(w2["tracks"])

    # A swap keeps the song's count; switched off in all pools but one, it is free.
    today = clock.day.isoformat()
    led = service._ledger(clock.day, 30)
    song = played[0]
    count = len(led.plays(led.group("wakeup", song["track_id"]), "", today))
    live = {**client.catalog[song["track_id"]], "id": "t4998", "uri": "spotify:track:t4998"}
    client.catalog["t4998"] = {**live, "name": song["title"] + " - Live", "isrc": "LIVE"}
    run(service.pool_replace("candlelight", song["uri"], "t4998"))
    led = service._ledger(clock.day, 30)
    assert led.group("candlelight", "t4998") == led.group("wakeup", song["track_id"])
    assert count >= 1 and len(led.plays(led.group("candlelight", "t4998"), "", today)) == count
    run(service.pool_set_active("wakeup", w1_shared[0]["uri"], False))
    clock.advance()
    nxt = run(service.generate("candlelight", dry_run=True))
    assert w1_shared[0]["uri"] not in {
        h["uri"] for h in nxt["held_back"] if h["reason"].startswith("global rest")
    }


def test_global_rest_spaces_shared_songs_and_keeps_lists_full(svc):
    service, client, clock = svc
    add_wakeup(service, client)
    run(service.global_config(global_rest_days=9))
    plays: dict[str, list[dt.date]] = collections.defaultdict(list)
    for _ in range(90):
        for rotation, size in (("candlelight", 24), ("wakeup", 10)):
            res = run(service.generate(rotation))
            assert len(res["tracks"]) == size, (rotation, clock.day, res["relaxations"])
            for t in res["tracks"]:
                if t["track_id"] in SHARED:
                    plays[t["track_id"]].append(clock.day)
        clock.advance()
    assert len(plays) == len(SHARED)
    windows = [START + dt.timedelta(days=s) for s in range(30, 90 - 29)]  # every 30-day window
    for days in plays.values():
        assert all((b - a).days >= 10 for a, b in zip(days, days[1:], strict=False)), days
        assert all(sum(w <= x < w + dt.timedelta(days=30) for x in days) <= 3 for w in windows)


def test_global_counts_hand_built_lists_and_the_shared_fields(svc):
    service, client, clock = svc
    add_wakeup(service, client)
    c1 = run(service.generate("candlelight", pin=[{"position": 1, "uri": "t001"}]))
    song = c1["tracks"][0]
    clock.advance()
    run(service.generate("wakeup", pin=[{"position": 1, "uri": song["uri"]}]))
    counts = run(service.global_counts(shared_only=True))
    assert counts["shared_songs"] == 13 and counts["global_rest_days"] == 0
    top = counts["songs"][0]
    assert top["uri"] == song["uri"] and top["plays"] == {"candlelight": 1, "wakeup": 1}
    assert top["total"] == 2 and top["last_play"] == {"date": clock.day.isoformat(), "by": "wakeup"}
    assert top["pools"] == {"candlelight": "active", "wakeup": "active"} and "free_from" not in top
    run(service.global_config(global_rest_days=9))
    top = run(service.global_counts(limit=1))["songs"][0]
    assert top["free_from"] == (clock.day + dt.timedelta(days=10)).isoformat()
    with pytest.raises(ToolError, match="days must be 1-366"):
        run(service.global_counts(days=0))

    # A hand-built list counts once, on its date; rotation lists and others' lists are refused.
    client.playlists["special"] = {
        "name": "Candlelight\n\t#2",  # Spotify text: a reason gets one plain line of it
        "owner_id": ME,
        "items": [client.catalog["t030"], client.catalog["t050"]],
    }
    client.playlists["huge"] = {**client.playlists["special"], "hidden": 199}  # 201 tracks
    with pytest.raises(ToolError, match="in the future"):
        run(service.count_playlist("special", (clock.day + dt.timedelta(days=1)).isoformat()))
    with pytest.raises(ToolError, match="you own"):
        run(service.count_playlist("followed", START.isoformat()))
    with pytest.raises(ToolError, match="dated list"):
        run(service.count_playlist(c1["playlist_id"], START.isoformat()))
    with pytest.raises(ToolError, match="at most 200 tracks"):
        run(service.count_playlist("huge", START.isoformat()))
    real_get_playlist = client.get_playlist

    async def sizeless(playlist_id, market=None):
        return {k: v for k, v in (await real_get_playlist(playlist_id)).items() if k != "tracks"}

    client.get_playlist = sizeless
    with pytest.raises(ToolError, match="did not report the playlist's size"):
        run(service.count_playlist("special", START.isoformat()))
    client.get_playlist = real_get_playlist
    client.playlists["blank"] = {**client.playlists["special"], "name": "\n\x07\t"}
    assert run(service.count_playlist("blank", START.isoformat()))["playlist"] == "blank"
    first = run(service.count_playlist("special", START.isoformat()))
    assert first["tracks"] == 2 and first["playlist"] == "Candlelight #2"
    again = run(service.count_playlist("spotify:playlist:special", START.isoformat()))
    assert again["counted"] is False and again["tracks"] == 2
    led = service._ledger(clock.day, 30)
    today = clock.day.isoformat()
    assert (START.isoformat(), "list Candlelight #2") in led.plays(
        led.group("wakeup", "t4999"), "", today
    )

    # The informing fields: status, the pool list, pool_add and find_tracks.
    st = run(service.status("wakeup"))
    assert st["global"]["shared_songs"] == 13 and st["global"]["rest_days"] == 9
    assert st["global"]["resting"] >= 1
    listed = {r["uri"]: r for r in run(service.pool_list("wakeup"))}
    assert listed[song["uri"]]["shared"] and listed[song["uri"]]["global_count_30d"] == 2
    other = next(t for t in c1["tracks"] if t["track_id"] not in SHARED | {"t030"})
    added = run(service.pool_add("wakeup", other["uri"], 1, "fits", allow_owned=True))
    assert added["other_pools"] == ["candlelight"] and added["global_count_30d"] == 1
    query = {"title": other["title"], "artist": other["artist"]}
    match = run(service.find_tracks([query], rotation="wakeup"))["results"][0]["match"]
    assert match["other_pools"] == ["candlelight"] and match["global_count_30d"] == 1


def test_retention_counts_days_and_keeps_newest(svc):
    service, client, clock = svc
    run(service.config("candlelight", retention_days=2))
    run(service.generate("candlelight"))  # day 1
    clock.advance(5)
    run(service.generate("candlelight"))  # day 6: day 1 is older than 2 days
    assert client.names("unfollow_playlist") == [("unfollow_playlist", "PL1")]
    client.calls.clear()
    clock.advance(5)
    run(service.config("candlelight", retention_days=1))
    run(service.generate("candlelight"))  # day 11
    assert client.names("unfollow_playlist") == [("unfollow_playlist", "PL2")]
    assert client.daily() == ["PL3"]


def test_config_upper_bounds_and_shape_consistency(svc):
    service, _, _ = svc
    for field, value in (
        ("retention_days", 10**7),
        ("period_days", 400),
        ("pool_floor", 10**6),
        ("new_song_then_every_days", 400),
    ):
        with pytest.raises(ToolError, match="at most"):
            run(service.config("candlelight", **{field: value}))
    with pytest.raises(ToolError, match="retention_days 7 would unfollow"):
        run(service.config("candlelight", period_days=7))
    run(
        service.config(
            "candlelight",
            position_rules=[{"position": "first", "artist": "Sade", "movements": [1, 2]}],
        )
    )
    with pytest.raises(ToolError, match="movements must be"):
        run(service.config("candlelight", movements=1))  # the rule still names movement 2
    run(service.config("candlelight", position_rules=[]))
    assert run(service.config("candlelight", movements=1))["config"]["per_movement"] == 24


def test_snapshot_before_destructive_ops(tmp_path):
    client = catalog()
    service = RotationService(Store(str(tmp_path / "r.db")), client, now=Clock(START))
    run(service.seed("candlelight", VOLS))
    res = run(service.seed("candlelight", ["vol1"], reset=True, confirm="candlelight"))
    assert res["snapshot"] and res["snapshot"].endswith(".reset.bak.db")
    assert (tmp_path / res["snapshot"].rsplit("/", 1)[1]).stat().st_mode & 0o777 == 0o600
    assert run(service.status("candlelight"))["pool"]["active"] == 24
    token = run(service.delete("candlelight"))["confirm"]
    gone = run(service.delete("candlelight", confirm=token))
    assert gone["snapshot"].endswith(".delete.bak.db")
    assert len(list(tmp_path.glob("*.bak.db"))) == 2


def test_debut_false_sits_out_the_day_it_was_added(svc):
    service, _, clock = svc
    run(service.pool_add("candlelight", "t960", 3, "fits", debut=False))
    res = run(service.generate("candlelight", dry_run=True))
    assert "spotify:track:t960" not in {t["uri"] for t in res["tracks"]}
    assert res["held_back"] == [
        {
            "uri": "spotify:track:t960",
            "title": "Beyond",
            "artist": "Leon Bridges",
            "reason": "added today without a debut",
        }
    ]
    tomorrow = (clock.day + dt.timedelta(days=1)).isoformat()
    assert run(service.generate("candlelight", tomorrow, dry_run=True))["held_back"] == []


def test_a_debut_is_owed_to_the_next_run_and_history_carries_uris(svc):
    service, _, clock = svc
    run(service.pool_add("candlelight", "t960", 3, "fits"))  # no run on the day it is added
    clock.advance()
    res = run(service.generate("candlelight"))
    assert [t["uri"] for t in res["tracks"] if t["bucket"] == "debut"] == ["spotify:track:t960"]
    clock.advance()
    nxt = run(service.generate("candlelight", dry_run=True))
    assert not [t for t in nxt["tracks"] if t["bucket"] == "debut"]  # owed once, not forever
    hist = run(service.history("candlelight"))
    assert {t["uri"] for t in hist[0]["tracks"]} == {t["uri"] for t in res["tracks"]}


def test_exclude_and_pin_steer_one_run_without_touching_the_pool(svc):
    service, _, clock = svc
    pool = run(service.pool_list("candlelight", sort="movement"))
    sades = [p["uri"] for p in pool if p["artist"] == "Sade"]
    run(service.config("candlelight", position_rules=[{"position": "first", "artist": "Sade"}]))
    base = run(service.generate("candlelight", dry_run=True))
    out = base["tracks"][5]["uri"]
    opener, closer = sades[-1], sades[-2]
    kw = {
        "exclude": [out, "spotify:track:t999"],
        "pin": [{"position": "first", "uri": opener}, {"position": "last", "uri": closer}],
    }
    dry = run(service.generate("candlelight", dry_run=True, **kw))
    assert dry["tracks"][0]["uri"] == opener and dry["tracks"][-1]["uri"] == closer
    assert out not in {t["uri"] for t in dry["tracks"]}
    assert [(h["uri"], h["reason"]) for h in dry["held_back"]] == [(out, "excluded for this run")]
    assert dry["exclude_not_in_pool"] == ["spotify:track:t999"]
    rules = {r["position"]: r for r in dry["rule_report"]["position_rules"]}
    assert set(rules) == {1, 24} and all(r["met"] and r["pinned"] for r in rules.values())
    real = run(service.generate("candlelight", **kw))
    assert [t["uri"] for t in real["tracks"]] == [t["uri"] for t in dry["tracks"]]
    assert run(service.status("candlelight"))["pool"]["inactive"] == 0  # nothing switched off

    clock.advance()
    with pytest.raises(ToolError, match="R1"):
        run(service.generate("candlelight", dry_run=True, pin=[{"position": 1, "uri": opener}]))
    with pytest.raises(ToolError, match="held back"):
        run(
            service.generate(
                "candlelight",
                dry_run=True,
                exclude=[sades[0]],
                pin=[{"position": 2, "uri": sades[0]}],
            )
        )
    with pytest.raises(ToolError, match="not an active track"):
        run(service.generate("candlelight", dry_run=True, pin=[{"position": 2, "uri": "t999"}]))
    with pytest.raises(ToolError, match="position must be"):
        run(service.generate("candlelight", dry_run=True, pin=[{"position": 25, "uri": sades[3]}]))


def test_exclusive_rotations_never_share_a_live_song(svc):
    service, client, _ = svc
    run(service.seed("second", ["vol1", "vol2"]))  # the same songs as candlelight's vols 1-2
    run(service.config("second", exclusive=True))

    async def both():  # started at the same moment: the second must see the first's list
        return await asyncio.gather(service.generate("candlelight"), service.generate("second"))

    cand, sec = run(both())
    cand_uris = {t["uri"] for t in cand["tracks"]}
    assert len(sec["tracks"]) == 24 and not cand_uris & {t["uri"] for t in sec["tracks"]}
    held = {h["uri"] for h in sec["held_back"]}
    assert held and held <= cand_uris
    assert {h["reason"] for h in sec["held_back"]} == {"on the candlelight list of 2026-10-19"}

    second_pool = {p["uri"] for p in run(service.pool_list("second", active_only=False))}
    outside = next(u for u in sorted(cand_uris) if u not in second_pool)
    chk = run(service.library_check([outside], rotation="second"))["tracks"][0]
    assert chk["on_live_lists"] == [
        {"rotation": "candlelight", "date": "2026-10-19", "playlist_name": cand["playlist_name"]}
    ]
    with pytest.raises(ToolError, match="exclusive"):
        run(service.pool_add("second", outside, 1, "fits", allow_owned=True))

    service._store.mark_playlist_removed(
        "candlelight", "2026-10-19"
    )  # the list is gone: free again
    assert run(service.generate("second", "2026-10-20", dry_run=True))["held_back"] == []


def test_weekend_skips_a_movement_and_keeps_the_length(svc):
    service, _, clock = svc
    with pytest.raises(ToolError, match="1-4"):
        run(service.config("candlelight", weekend_skip_movements=[5]))
    with pytest.raises(ToolError, match="evenly"):
        run(service.config("candlelight", weekend_skip_movements=[1, 2, 3, 4]))
    run(service.config("candlelight", weekend_skip_movements=[4]))
    sat = run(service.generate("candlelight", "2026-10-24", dry_run=True))
    assert len(sat["tracks"]) == 24 and {t["movement"] for t in sat["tracks"]} == {1, 2, 3}
    assert sat["rule_report"]["skipped_movements"] == [4]
    mon = run(service.generate("candlelight", "2026-10-26", dry_run=True))
    assert {t["movement"] for t in mon["tracks"]} == {1, 2, 3, 4}
    assert "skipped_movements" not in mon["rule_report"]
    with pytest.raises(ToolError, match="weekend_skip_movements"):
        run(service.config("candlelight", movements=3, per_movement=8))  # the shape is re-checked

    clock.day = dt.date(2026, 10, 24)  # a Saturday: a new song of the skipped tier waits
    run(service.pool_add("candlelight", "t960", 4, "fits"))
    sat = run(service.generate("candlelight", dry_run=True))
    waiting = [h for h in sat["held_back"] if h["uri"] == "spotify:track:t960"]
    assert waiting and "skipped on weekends" in waiting[0]["reason"]
    clock.day = dt.date(2026, 10, 26)
    mon = run(service.generate("candlelight", dry_run=True))
    assert [t["uri"] for t in mon["tracks"] if t["bucket"] == "debut"] == ["spotify:track:t960"]


def test_songs_removed_in_the_app_are_quarantined_before_the_next_pick(svc):
    service, client, clock = svc
    client.playlists["quar"] = {
        "name": "4 Collection - Quarantine",
        "owner_id": ME,
        "items": [],
        "public": False,
    }
    with pytest.raises(ToolError, match="you own"):
        run(service.config("candlelight", quarantine_playlist_id="followed"))
    run(service.config("candlelight", quarantine_playlist_id="spotify:playlist:quar"))
    d1 = run(service.generate("candlelight"))
    gone = [t["uri"] for t in d1["tracks"][:2]]
    listed = client.playlists[d1["playlist_id"]]
    listed["items"] = [t for t in listed["items"] if t["uri"] not in gone]  # removed in the app

    clock.advance()
    dry = run(service.generate("candlelight", dry_run=True))
    assert {h["uri"] for h in dry["held_back"] if h["reason"].endswith("quarantined")} == set(gone)
    assert run(service.status("candlelight"))["pool"]["inactive"] == 0  # a dry run changes nothing
    real = run(service.generate("candlelight"))
    assert [q["uri"] for q in real["quarantined"]["tracks"]] == gone
    assert real["quarantined"]["errors"] == [] and not set(gone) & {
        t["uri"] for t in real["tracks"]
    }
    assert [t["uri"] for t in client.playlists["quar"]["items"]] == gone
    assert run(service.status("candlelight"))["pool"]["inactive"] == 2

    run(service.pool_set_active("candlelight", gone[0], True))  # Marc wants it back
    clock.advance()
    nxt = run(service.generate("candlelight", dry_run=True))
    assert not [h for h in nxt["held_back"] if h["reason"].endswith("quarantined")]

    listed["items"].append({"name": "Unavailable", "id": None, "uri": None, "artists": []})
    nxt = run(service.generate("candlelight", dry_run=True))
    assert any("unavailable items" in n for n in nxt["quarantine_notes"])
    listed["items"].pop()

    # fail closed: a short read, or more than a quarter of a list missing at once, takes nothing out
    d3 = run(service.generate("candlelight"))
    third = client.playlists[d3["playlist_id"]]
    third["hidden"] = 1  # Spotify reports one more item than the read returns
    third["items"] = third["items"][:-1]
    nxt = run(
        service.generate(
            "candlelight", (clock.day + dt.timedelta(days=1)).isoformat(), dry_run=True
        )
    )
    assert any("read 23 of 24 items, not checked" in n for n in nxt["quarantine_notes"])
    third["hidden"] = 0
    third["items"] = third["items"][:12]
    nxt = run(
        service.generate(
            "candlelight", (clock.day + dt.timedelta(days=1)).isoformat(), dry_run=True
        )
    )
    assert any("12 of 24 songs missing" in n for n in nxt["quarantine_notes"])
    assert not [h for h in nxt["held_back"] if h["reason"].endswith("quarantined")]

    with pytest.raises(ToolError, match="must differ"):
        run(service.config("candlelight", pool_playlist_id="quar"))
    with pytest.raises(ToolError, match="dated rotation list"):
        run(service.config("candlelight", pool_playlist_id=d3["playlist_id"]))


def test_new_songs_per_run_and_the_pool_playlist(svc):
    service, client, _ = svc
    client.playlists["poolpl"] = {"name": "4 Collection - Candlelight", "owner_id": ME, "items": []}
    with pytest.raises(ToolError, match="1-10"):
        run(service.config("candlelight", new_songs_per_run=0))
    run(service.config("candlelight", new_songs_per_run=2, pool_playlist_id="poolpl"))
    assert run(service.status("candlelight"))["new_songs_due"] == 2
    first = run(service.pool_add("candlelight", "t960", 3, "fits"))
    assert first["pool_playlist"] == "added"
    st = run(service.status("candlelight"))
    assert st["new_songs_due"] == 1 and st["new_song_due"] is True
    run(service.pool_add("candlelight", "t962", 1, "fits"))
    assert run(service.status("candlelight"))["new_songs_due"] == 0

    def listed():
        return [t["uri"] for t in client.playlists["poolpl"]["items"]]

    assert listed() == ["spotify:track:t960", "spotify:track:t962"]
    off = run(service.pool_set_active("candlelight", "t960", False))
    assert off["pool_playlist"] == "removed" and listed() == ["spotify:track:t962"]
    run(service.pool_set_active("candlelight", "t960", True))
    run(service.pool_set_active("candlelight", "t962", True))  # unchanged: nothing synced
    assert listed() == ["spotify:track:t962", "spotify:track:t960"]  # back once, never twice
    run(service.config("candlelight", pool_playlist_id=""))
    assert "pool_playlist" not in run(service.pool_set_active("candlelight", "t960", False))


def test_languages_years_and_their_caps(svc):
    service, client, _ = svc
    st = run(service.status("candlelight"))
    assert st["languages"] == {"?": 143} and st["release_years_missing"] == 0  # seeded: looked up
    pool = run(service.pool_list("candlelight", sort="movement"))
    french = [p["uri"] for p in pool[::4]]
    tagged = run(service.pool_set_lang("candlelight", [*french, "t999"], "FR"))
    assert tagged == {"lang": "fr", "changed": len(french), "not_in_pool": ["t999"]}
    run(service.pool_set_lang("candlelight", [p["uri"] for p in pool[1::4]], "en"))
    assert run(service.status("candlelight"))["languages"]["fr"] == len(french)
    with pytest.raises(ToolError, match="ISO 639-1"):
        run(service.pool_set_lang("candlelight", french, "french"))

    with pytest.raises(ToolError, match="lang_max_pct"):
        run(service.config("candlelight", lang_max_pct={"fr": 0}))
    with pytest.raises(ToolError, match="vintage_before"):
        run(service.config("candlelight", vintage_before=1800))
    run(service.config("candlelight", lang_max_pct={"fr": 25}, vintage_before=1970))
    res = run(service.generate("candlelight", dry_run=True))
    report = res["rule_report"]
    assert report["languages"].get("fr", 0) <= 6  # 25% of 24
    assert report["vintage"] == {"before": 1970, "value": 0, "max": 1}  # no years known yet

    store = service._store  # a pool from before years were stored: enrich looks them up
    for p in pool[:3]:
        tid = p["uri"].split(":")[-1]
        store.update_pool_track("candlelight", tid, {"release_year": None})
        client.catalog[tid]["release_date"] = "1968-05-01"
    assert run(service.status("candlelight"))["release_years_missing"] == 3
    out = run(service.pool_enrich("candlelight", limit=2))
    assert out == {"filled": 2, "unknown": 0, "not_found": [], "left": 1}
    assert run(service.pool_enrich("candlelight"))["left"] == 0
    res = run(service.generate("candlelight", dry_run=True))
    assert res["rule_report"]["vintage"]["value"] <= 1

    added = run(service.pool_add("candlelight", "t960", 3, "fits", lang="en"))
    assert added["lang"] == "en" and added["release_year"] == 0  # the fake has no release date
    assert run(service.pool_update("candlelight", "t960", lang=""))["changed"] == ["lang"]


def test_find_tracks_resolves_many_songs_in_one_call(svc):
    service, client, _ = svc
    res = run(
        service.find_tracks(
            [
                {"title": "Beyond", "artist": "Leon Bridges"},
                {"title": "Simply Beautiful", "artist": "Al Green"},
                {"title": "Nothing", "artist": "Nobody"},
            ],
            rotation="candlelight",
        )
    )
    assert (res["found"], res["not_found"]) == (2, 1)
    beyond, simply, nothing = res["results"]
    assert beyond["match"]["uri"] == "spotify:track:t960"
    assert beyond["match"]["in_pool"] is False and beyond["match"]["playlists"] == []
    uris = {simply["match"]["uri"], *(a["uri"] for a in simply["alternatives"])}
    assert uris == {"spotify:track:t901", "spotify:track:t961"}  # remasters match too
    assert any(p["playlist_name"] == "3 Mood - Weekend" for p in simply["match"]["playlists"])
    assert nothing["match"] is None and nothing["candidates"] == []
    assert all(c[2] == "PT" for c in client.names("search"))  # the rotation's market
    with pytest.raises(ToolError, match="1-50"):
        run(service.find_tracks([{"title": "a", "artist": "b"}] * 51))
    with pytest.raises(ToolError, match="title and artist"):
        run(service.find_tracks([{"title": "a"}]))
    with pytest.raises(ToolError, match="market"):
        run(service.find_tracks([{"title": "a", "artist": "b"}], market="pt;x"))
    run(service.find_tracks([{"title": 'Be\\yond"', "artist": "Leon"}]))
    assert client.names("search")[-1][1] == 'track:"Be yond" artist:"Leon"'  # syntax stripped
