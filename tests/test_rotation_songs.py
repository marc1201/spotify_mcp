"""Pure tests for song identity across rotations and the plays ledger."""

from __future__ import annotations

from spotify_mcp.rotation import songs


def entry(tid: str, title: str, artists: list[str], isrc: str | None = None) -> dict:
    return {"track_id": tid, "isrc": isrc, "title": title, "artists": artists}


def test_one_song_by_id_isrc_or_title_and_one_artist():
    g = songs.song_groups(
        [
            entry("a", "Home Again", ["Michael Kiwanuka"], "I1"),
            entry("b", "Home Again - Live", ["Michael Kiwanuka", "Guest"], "I2"),  # title+artist
            entry("c", "Other Title", ["Someone"], "I2"),  # the ISRC of b: joins, transitively
            entry("a", "Relinked", ["X"]),  # the id of a
            entry("d", "Home Again", ["Another Singer"]),  # a cover: another song
            entry("e", "東京", ["宇多田ヒカル"]),  # normalizes to nothing: matches nothing
            entry("f", "大阪", ["宇多田ヒカル"]),
            entry("g", "Home again (2010 Remaster)", ["michael kiwanuka"]),
        ]
    )
    assert g[0] == g[1] == g[2] == g[3] == g[7]
    assert len({g[0], g[4], g[5], g[6]}) == 4
    assert songs.same_song(
        entry("x", "Sage nein! (Live)", ["Wader", "Wecker"]), entry("y", "Sage Nein!", ["Wecker"])
    )
    assert not songs.same_song(entry("x", "東京", ["A"]), entry("y", "大阪", ["A"]))


def test_ledger_shares_counts_and_skips_a_run():
    pool = [
        {
            **entry("a", "Home Again", ["Michael Kiwanuka"], "I1"),
            "rotation_id": "wakeup",
            "active": True,
        },
        {
            **entry("b", "Home Again", ["Michael Kiwanuka"], "I9"),
            "rotation_id": "melancholy",
            "active": True,
        },
        {**entry("c", "Solo", ["Y"], "I3"), "rotation_id": "candlelight", "active": True},
        {**entry("c", "Solo", ["Y"], "I3"), "rotation_id": "wakeup", "active": False},
    ]
    plays = [
        {"rotation_id": "wakeup", "run_date": "2026-12-20", "track_id": "a"},
        {"rotation_id": "melancholy", "run_date": "2026-12-27", "track_id": "b"},
        {"rotation_id": "candlelight", "run_date": "2026-12-27", "track_id": "c"},
        {"rotation_id": "gone", "run_date": "2026-12-27", "track_id": "zz"},  # no pool row: ignored
    ]
    extra = [
        {
            **entry("live", "Home Again (Live)", ["Michael Kiwanuka"]),
            "playlist_name": "Candlelight #2",
            "play_date": "2026-12-12",
        }
    ]
    probes = [entry("new", "Anything", [], "I1")]
    led = songs.Ledger(pool, plays, extra, probes)
    home, solo = led.group("wakeup", "a"), led.group("candlelight", "c")
    assert led.group("melancholy", "b") == home == led.probe(0)
    assert led.shared(home) and not led.shared(solo)  # solo is switched off in wakeup
    assert led.pools(solo) == {"candlelight": True, "wakeup": False}
    assert led.plays(home, "2026-12-01", "2026-12-31") == [
        ("2026-12-27", "melancholy"),
        ("2026-12-20", "wakeup"),
        ("2026-12-12", "list Candlelight #2"),
    ]
    assert led.plays(home, "2026-12-21", "2026-12-31", skip=("melancholy", "2026-12-27")) == []
    assert led.songs() == sorted({home, solo}) and len(led.rows(home)) == 2


def test_a_counted_duet_or_a_probe_never_joins_two_pool_songs():
    pool = [
        {**entry("a", "Hello", ["Adele"]), "rotation_id": "r1", "active": True},
        {**entry("b", "Hello", ["Lionel Richie"]), "rotation_id": "r2", "active": True},
    ]
    duet = entry("x", "Hello", ["Adele", "Lionel Richie"])
    extra = [{**duet, "playlist_name": "Mix", "play_date": "2026-12-01"}]
    led = songs.Ledger(pool, [], extra, probes=[duet, entry("z", "Nothing", ["Nobody"])])
    adele, lionel = led.group("r1", "a"), led.group("r2", "b")
    assert adele != lionel and not led.shared(adele)
    assert led.probe(0) == adele and led.probe(1) is None  # a probe in no pool: no song
    assert led.plays(adele, "", "9") == [("2026-12-01", "list Mix")]
    assert led.plays(lionel, "", "9") == []
    assert led.pools(None) == {} and led.plays(None, "", "9") == [] and not led.shared(None)
