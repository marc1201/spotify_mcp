"""Pure tests for the selection engine: bucket boundaries, determinism, and the spec's acceptance
simulation (a year of daily runs with new songs; R1-R4 must hold every single day)."""

from __future__ import annotations

import collections
import copy
import datetime as dt
import random

from spotify_mcp.rotation import engine

CFG = dict(
    size=24, per_movement=6, cap_3_4=4, cap_3_5=12, min_fresh=5, artist_cap=3, lookahead_margin=1
)


def build_pool(seed: int = 1, inactive_artists: tuple[str, ...] = ()) -> list[dict]:
    """143 tracks over six volumes (vol 3 has 23), an artist mix like the real Candlelight pool."""
    r = random.Random(seed)
    artists = (
        ["Sade"] * 15
        + ["Cigarettes After Sex"] * 11
        + ["Beach House"] * 6
        + ["Mazzy Star"] * 6
        + ["Portishead"] * 6
        + ["Hooverphonic"] * 6
        + ["Massive Attack"] * 4
        + ["D'Angelo"] * 4
        + ["FKA twigs"] * 2
        + ["Sabrina Claudio"] * 3
    )
    i = 0
    while len(artists) < 143:
        artists += [f"Artist {i}"] * r.choice([1, 1, 2, 2, 3, 4])
        i += 1
    artists = artists[:143]
    r.shuffle(artists)
    pool, k = [], 0
    for vol in range(1, 7):
        for pos in range(1, (23 if vol == 3 else 24) + 1):
            a = artists[k]
            k += 1
            pool.append(
                dict(
                    id=f"t{k:03d}",
                    artist=a,
                    move=min(4, (pos - 1) // 6 + 1),
                    src_pos=pos,
                    count=0,
                    last=None,
                    active=a not in inactive_artists,
                )
            )
    return pool


def test_bucket_boundaries():
    assert [engine.bucket_of(g) for g in (1, 2, 3, 4, 5, 6, 7, 8, 30)] == [
        "X",
        "X",
        "A",
        "A",
        "B",
        "C6",
        "C7",
        "F",
        "F",
    ]
    assert engine.bucket_of(engine.NEVER_PLAYED) == "F"
    assert engine.gap_of({"last": None}, dt.date(2026, 1, 1)) == engine.NEVER_PLAYED
    assert engine.gap_of({"last": dt.date(2026, 1, 1)}, dt.date(2026, 1, 4)) == 3


def test_same_seed_is_independent_of_pool_order():
    today = dt.date(2026, 11, 1)
    pool = build_pool()
    r = random.Random(5)
    for s in pool:
        s["count"] = r.randint(0, 3)
        s["last"] = today - dt.timedelta(days=r.randint(1, 12))
    shuffled = copy.deepcopy(pool)
    random.Random(9).shuffle(shuffled)
    a = engine.select(pool, today, random.Random("candlelight:2026-11-01"), CFG)
    b = engine.select(shuffled, today, random.Random("candlelight:2026-11-01"), CFG)
    assert [s["id"] for s in a.tracks] == [s["id"] for s in b.tracks]
    assert a.movements == b.movements and a.report == b.report


def simulate(days: int, new_songs: bool = True, inactive: tuple[str, ...] = (), cfg=CFG, rules=()):
    start = dt.date(2026, 10, 19)
    pool = build_pool(inactive_artists=inactive)
    r = random.Random(42)
    last_new = start - dt.timedelta(days=1)
    fails: collections.Counter[str] = collections.Counter()
    relax_days = 0
    spreads = []
    nid = 1000
    for d in range(days):
        today = start + dt.timedelta(days=d)
        active = [s for s in pool if s["active"]]
        due = new_songs and (
            today <= dt.date(2026, 12, 31) or (today - last_new).days >= 6 or len(active) < 144
        )
        debut: list[str] = []
        if due:
            per_artist = collections.Counter(s["artist"] for s in active)
            cands = [
                a for a in [f"New {j}" for j in range(60)] + ["Portishead"] if per_artist[a] < 5
            ]
            nid += 1
            pool.append(
                dict(
                    id=f"n{nid}",
                    artist=r.choice(cands),
                    move=r.randint(1, 4),
                    src_pos=99,
                    count=min(s["count"] for s in active),
                    last=None,
                    active=True,
                )
            )
            debut, last_new = [f"n{nid}"], today
        sel = engine.select(
            pool, today, random.Random(f"candlelight:{today}"), cfg, debut, position_rules=rules
        )
        chosen = sel.tracks
        for rule in rules:
            at = chosen[rule["position"] - 1]
            if at["artist"] != rule["artist"] or sel.pinned.get(rule["position"]) != at["id"]:
                fails["pin"] += 1
        gaps = [engine.gap_of(s, today) for s in chosen]
        x = cfg.get("exclude_periods", engine.EXCLUDE_PERIODS)
        if any(g <= x for g in gaps):
            fails["R1"] += 1
        if sum(x < g <= x + 2 for g in gaps) > cfg["cap_3_4"]:
            fails["R2"] += 1
        if sum(x < g <= x + 3 for g in gaps) > cfg["cap_3_5"]:
            fails["R3"] += 1
        if (
            sum(g >= cfg.get("rested_periods", engine.RESTED_PERIODS) for g in gaps)
            < cfg["min_fresh"]
        ):
            fails["R4"] += 1
        if len(chosen) != cfg["size"]:
            fails["short"] += 1
        if max(collections.Counter(s["artist"] for s in chosen).values()) > cfg["artist_cap"]:
            fails["artist"] += 1
        if any(a["artist"] == b["artist"] for a, b in zip(chosen, chosen[1:], strict=False)):
            fails["adjacent"] += 1
        if set(debut) - {s["id"] for s in chosen}:
            fails["debut"] += 1
        moves = collections.Counter(sel.movements[s["id"]] for s in chosen)
        if not sel.relaxations and any(moves[m] != cfg["per_movement"] for m in range(1, 5)):
            fails["movement"] += 1
        relax_days += bool(sel.relaxations)
        for s in chosen:
            s["count"] += 1
            s["last"] = today
        if d >= 30:
            counts = [s["count"] for s in pool if s["active"]]
            spreads.append(max(counts) - min(counts))
    return dict(fails), relax_days, max(spreads, default=0)


def test_year_of_daily_runs_holds_every_rule():
    fails, relax_days, _spread = simulate(439)
    assert fails == {}
    assert relax_days == 0


def test_year_with_vocal_filter_tracks_inactive():
    fails, _relax, _spread = simulate(439, inactive=("FKA twigs", "Sabrina Claudio"))
    assert fails == {}


def test_rest_window_and_rested_threshold_move_every_band():
    # exclude 3, rested 9: X 1-3, A 4-5, B 6, C6 7, C7 8, F 9+
    assert [engine.bucket_of(g, 3, 9) for g in range(1, 11)] == [
        *["X"] * 3,
        *["A"] * 2,
        "B",
        "C6",
        "C7",
        "F",
        "F",
    ]
    # rested at exclude + 5, the closest the config allows: no C6 left
    assert [engine.bucket_of(g, 2, 7) for g in range(1, 9)] == [
        *["X", "X", "A", "A", "B"],
        *["C7", "F", "F"],
    ]
    # The rules hold with the bands moved. A three-day window can leave a list short with this
    # 143-track pool (R1 to R3 are never relaxed); a short list is logged, not a failure.
    for exclude, rested in ((3, 8), (1, 6)):
        cfg = {**CFG, "exclude_periods": exclude, "rested_periods": rested}
        fails, _relax, _spread = simulate(200, cfg=cfg)
        assert not {"R1", "R2", "R3", "artist"} & set(fails), (exclude, rested, fails)


def test_no_new_songs_only_borrows_movements():
    fails, relax_days, _spread = simulate(365, new_songs=False)
    assert fails == {}
    assert 0 < relax_days < 60  # fallbacks happen, rules never break


def test_order_separates_artists_and_keeps_movement_sequence():
    chosen = [
        dict(id="a1", artist="Sade", move=1, src_pos=1),
        dict(id="a2", artist="Sade", move=1, src_pos=2),
        dict(id="a3", artist="Sade", move=1, src_pos=3),
        dict(id="b1", artist="Beach House", move=1, src_pos=4),
        dict(id="c1", artist="Portishead", move=1, src_pos=5),
        dict(id="d1", artist="Mazzy Star", move=1, src_pos=6),
        dict(id="e1", artist="Sade", move=2, src_pos=7),
        dict(id="f1", artist="Cat Power", move=2, src_pos=8),
    ]
    out = engine.order(chosen, {s["id"]: s["move"] for s in chosen})
    assert [s["id"] for s in out][:6] != ["a1", "a2", "a3", "b1", "c1", "d1"]
    assert all(a["artist"] != b["artist"] for a, b in zip(out, out[1:], strict=False))
    assert [s["move"] for s in out] == sorted(s["move"] for s in out)


def test_order_shuffles_by_seed_and_varies_the_opener():
    names = ["Jack Johnson", "Michael Kiwanuka", "Norah Jones", "Bright Eyes", "James Taylor"]
    chosen = [dict(id=f"m{i}", artist=a, move=1, src_pos=i) for i, a in enumerate(names, 1)]
    chosen.append(dict(id="m6", artist="Feist", move=1, src_pos=6))
    chosen += [dict(id=f"n{i}", artist=f"Other {i}", move=2, src_pos=10 + i) for i in range(6)]
    slot = {s["id"]: s["move"] for s in chosen}

    def ids(**kw) -> list[str]:
        return [s["id"] for s in engine.order(chosen, slot, **kw)]

    source = ids()
    assert source[:6] == ["m1", "m2", "m3", "m4", "m5", "m6"]  # no rng: source order, as before
    days = [ids(rng=random.Random(f"wakeup:2026-12-{d:02d}:order")) for d in range(1, 15)]
    assert days[0] == ids(rng=random.Random("wakeup:2026-12-01:order"))  # same seed, same order
    assert all(set(d[:6]) == set(source[:6]) for d in days)  # each movement keeps its tracks
    assert len({tuple(d) for d in days}) == 14
    assert {d.index("m2") < d.index("m3") for d in days} == {True, False}  # the pair swaps

    for d in range(1, 15):  # five of the six opened lately: the sixth opens, whatever the shuffle
        out = engine.order(chosen, slot, rng=random.Random(f"x:{d}"), recent_openers=names)
        assert out[0]["artist"] == "Feist"
    lately = ["Feist", "Jack Johnson", "Feist", *names[1:]]  # all six did: the longest ago opens
    out = engine.order(chosen, slot, rng=random.Random("y"), recent_openers=lately)
    assert out[0]["artist"] == "James Taylor"
    pins = {"m4": (1, 0)}  # a pinned first slot: the opener is the slot after it
    out = engine.order(chosen, slot, pins, rng=random.Random("z"), recent_openers=names)
    assert out[0]["id"] == "m4" and out[1]["artist"] == "Feist"


def test_position_rules_pin_first_and_last_every_day():
    pool = build_pool()
    assert any(s["artist"] == "Sade" and s["move"] in (1, 2) for s in pool)
    assert any(s["artist"] == "Sade" and s["move"] in (3, 4) for s in pool)
    rules = [
        {"position": 1, "artist": "Sade", "movements": [1, 2]},
        {"position": 24, "artist": "Sade", "movements": [3, 4]},
    ]
    fails, relax_days, _spread = simulate(120, rules=rules)
    assert fails == {}  # includes the pin check and the adjacency check (slots 2 and 23 not Sade)
    assert relax_days == 0


def test_position_rule_borrows_or_relaxes_when_it_cannot_be_met():
    pool = build_pool()
    today = dt.date(2026, 11, 1)
    lonely = next(
        s for s in pool if s["move"] == 2 and sum(t["artist"] == s["artist"] for t in pool) == 1
    )
    rule = {"position": 1, "artist": lonely["artist"]}
    sel = engine.select(pool, today, random.Random(1), CFG, position_rules=[rule])
    assert sel.tracks[0]["id"] == lonely["id"] and sel.movements[lonely["id"]] == 1
    assert sel.relaxations == [f"position 1: {lonely['artist']} borrowed from movement 2"]
    sel = engine.select(
        pool, today, random.Random(1), CFG, position_rules=[{**rule, "movements": [1, 2]}]
    )
    assert sel.tracks[0]["id"] == lonely["id"] and sel.relaxations == []
    sel = engine.select(
        pool, today, random.Random(1), CFG, position_rules=[{"position": 24, "artist": "Nobody"}]
    )
    assert len(sel.tracks) == 24 and sel.pinned == {}
    assert sel.relaxations == ["position 24: no eligible Nobody track"]


def test_debut_moves_to_a_movement_with_room_or_is_logged():
    pool = build_pool()
    today = dt.date(2026, 11, 1)

    def new(i: str, artist: str, move: int) -> dict:
        return dict(id=i, artist=artist, move=move, src_pos=99, count=0, last=None, active=True)

    seven = [new(f"n{i}", f"New {i}", 2) for i in range(7)]  # one more than movement 2 holds
    sel = engine.select(pool + seven, today, random.Random(1), CFG, {s["id"] for s in seven})
    assert {s["id"] for s in seven} <= set(sel.movements) and len(sel.tracks) == 24
    assert sel.movements["n6"] == 1  # nearest movement with room; ties go to the lower one
    assert [r for r in sel.relaxations if r.startswith("debut")] == ["debut n6 moved to movement 1"]
    assert collections.Counter(sel.movements.values()) == {1: 6, 2: 6, 3: 6, 4: 6}

    twins = [new("m0", "Twin", 1), new("m1", "Twin", 1)]
    sel = engine.select(
        pool + twins, today, random.Random(1), {**CFG, "artist_cap": 1}, {"m0", "m1"}
    )
    assert "m0" in sel.movements and "m1" not in sel.movements
    assert "debut m1 not placed" in sel.relaxations  # never dropped silently


def test_track_pins_come_before_artist_rules():
    pool = build_pool()
    sades = [s for s in pool if s["artist"] == "Sade"]
    for s in sades:
        s["count"] = 1
    star = sades[-1]
    star["count"] = 0  # least played: the artist rule alone would take exactly this track
    rules = [
        {"position": 1, "artist": "Sade"},
        {"position": 24, "artist": "Sade", "track_id": star["id"]},
    ]
    sel = engine.select(pool, dt.date(2026, 11, 1), random.Random(1), CFG, position_rules=rules)
    assert sel.tracks[-1]["id"] == star["id"] and sel.pinned[24] == star["id"]
    assert sel.tracks[0]["artist"] == "Sade" and sel.tracks[0]["id"] != star["id"]
    gone = [{"position": 2, "artist": "X", "track_id": "nope"}]
    sel = engine.select(pool, dt.date(2026, 11, 1), random.Random(1), CFG, position_rules=gone)
    assert sel.relaxations == ["position 2: pinned track nope not placed"]


def test_movement_ids_leave_a_tier_out_and_keep_the_length():
    cfg = {**CFG, "per_movement": 8, "movement_ids": [1, 2, 3]}
    sel = engine.select(build_pool(), dt.date(2026, 11, 1), random.Random(1), cfg)
    assert len(sel.tracks) == 24 and all(s["move"] != 4 for s in sel.tracks)
    assert collections.Counter(sel.movements.values()) == {1: 8, 2: 8, 3: 8}
    played = [sel.movements[s["id"]] for s in sel.tracks]
    assert played == sorted(played) and sel.relaxations == []


def test_vintage_and_language_caps_hold_and_relax_only_when_short():
    pool = build_pool()
    for i, s in enumerate(pool):
        s["lang"] = "fr" if i % 3 == 0 else "en"
        s["year"] = 1965 if i % 10 == 0 else 1995
    cfg = {**CFG, "vintage_before": 1970, "vintage_max": 1, "lang_max": {"fr": 4}}
    sel = engine.select(pool, dt.date(2026, 11, 1), random.Random(1), cfg)
    assert len(sel.tracks) == 24 and sel.relaxations == []
    assert sum(s["lang"] == "fr" for s in sel.tracks) <= 4 and sel.report["languages"]["fr"] <= 4
    assert sum(s["year"] < 1970 for s in sel.tracks) <= 1 and sel.report["vintage"] <= 1

    for s in pool:
        s["lang"] = "fr"  # only French left: the cap would leave the list short
    sel = engine.select(pool, dt.date(2026, 11, 1), random.Random(1), cfg)
    assert len(sel.tracks) == 24
    assert sum(r.startswith("caps relaxed") for r in sel.relaxations) == 20
