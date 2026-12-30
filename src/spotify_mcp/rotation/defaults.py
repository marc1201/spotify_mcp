"""Rotation configs. The stored row for a rotation is created from these at seed time and then
edited through the rotation_config tool; BASE holds the structural defaults every rotation gets
unless its row overrides them. Percent rules are turned into counts from track_count at run time
(caps round down, minimums round up: 20% of 24 -> cap 4, minimum 5)."""

from __future__ import annotations

from typing import Any

BASE: dict[str, Any] = {
    "track_count": 24,
    "movements": 4,  # 1 = no arc: per_movement is the whole list and track movements are ignored
    "per_movement": 6,
    "period_days": 1,  # 1 = daily, 7 = weekly; every gap rule counts in periods
    "exclude_periods": 2,  # R1: a song sits out this many periods after a list (never relaxed)
    # R2 and R3 cap the two and the three periods right after that: gaps 3-4 and 3-5 by default.
    "cap_3_4_pct": 20,  # R2: at most this share from the first two periods after R1
    "cap_3_5_pct": 50,  # R3: at most this share from the first three periods after R1
    "min_fresh_pct": 20,  # R4: at least this share rested (rested_periods+ or never played)
    "rested_periods": 8,  # rested from this gap on; at least exclude_periods + 5
    "new_song_daily_until": "2026-12-31",  # R5: one new song every day up to and including this date
    "new_song_then_every_days": 7,  # R5 afterwards: one new song in every rolling window of this many days
    "artist_cap": 3,  # tracks per artist per daily playlist
    "max_pool_tracks_per_artist": 5,  # the new-song picker skips artists at or above this
    "lookahead_margin": 1,  # rested tracks kept in reserve for tomorrow beyond min_fresh
    "pool_floor": 144,  # 6 x track_count; below this new_song_due fires every day
    "mode": "dated",  # a new dated playlist each day ("rolling" is reserved for v2)
    "retention_days": 7,  # unfollow dated playlists older than this many days (newest always kept)
    "retention_lists": None,  # instead: keep the dated playlists of the newest N runs
    "timezone": "Europe/Lisbon",
    "market": "PT",
    "library_index_ttl_hours": 12,
    # Position rules: [{"position": 1 | "first" | "last", "artist": "Sade"}, ...]. That slot of
    # every daily playlist holds a track by that artist; unmet rules are logged as relaxations.
    "position_rules": [],
    # Exclusive: never pick a song that is on a dated list of another rotation still on Spotify
    # (matched by id, ISRC or normalized title + artist); pool_add refuses such a song too.
    "exclusive": False,
    # Movements left out on Saturdays and Sundays (in the rotation's time zone); the list keeps
    # track_count over the movements left, which must share it evenly: [4] of 4 x 6 -> 3 x 8.
    "weekend_skip_movements": [],
    # A song removed in the app from one of the rotation's dated lists still on Spotify leaves the
    # pool (switched off, history kept) and is added to this playlist, before the next pick. None
    # turns the check off.
    "quarantine_playlist_id": None,
    "new_songs_per_run": 1,  # how many new songs a due day takes (rotation_status: new_songs_due)
    # A playlist kept in step with the active pool: a song added or switched on is added to it,
    # one switched off or quarantined is removed. None: no pool playlist.
    "pool_playlist_id": None,
    # Caps per list: at most vintage_max tracks released before vintage_before (None: no cap),
    # and at most lang_max_pct percent per language ({"fr": 30}); tracks with no year or language
    # are not counted. Relaxed (and logged) only when they alone would leave the list short.
    "vintage_before": None,
    "vintage_max": 1,
    "lang_max_pct": {},
    # Order inside each movement: "shuffle", seeded by rotation and date so a dry run and the real
    # run agree, with the opener's artist varied over the last 7 runs; or "source", pool order.
    "order": "shuffle",
}

# Server-wide settings (rotation_global_config), the same for every rotation.
GLOBAL: dict[str, Any] = {
    # A song active in two or more pools rests this many days after any rotation's dated list
    # held it, before any rotation picks it again (9: back on day 10 at the earliest); 0 is off.
    "global_rest_days": 0,
}

CANDLELIGHT_TASTE_BRIEF = """\
Closer by Candlelight: slow-burn intimate music, four movements (first spark, drawing in, deep heat, afterglow).
Lanes: Sade-style soul; quiet storm and classic soul (Marvin Gaye, Teddy Pendergrass, Anita Baker, Barry White,
Roberta Flack); neo-soul (D'Angelo, Erykah Badu, Jill Scott, Lauryn Hill); slow R&B with warm low voices
(Leon Bridges, Giveon, Jordan Rakei); trip-hop and dream-pop (Portishead, Massive Attack, Morcheeba, Hooverphonic,
Cigarettes After Sex, Beach House, Mazzy Star); jazz vocal (Norah Jones, Melody Gardot); late-night songwriters
(Nick Cave, Leonard Cohen, Cat Power, Tracy Chapman); occasional Brazilian (Ceu, Marisa Monte).
Hard vocal filter: no thin, airy, breathy-whispery, pitched-up, strained or wailing falsetto voices.
Rejected before: FKA twigs, Sabrina Claudio, dvsn, Frank Ocean "Self Control", Maxwell "This Woman's Work",
Miguel "Adorn", Massive Attack "Angel". Avoid Bon Iver, Sufjan Stevens, Cocteau Twins, Minnie Riperton,
Smokey Robinson, Curtis Mayfield, Chris Isaak.
Nothing fast, no hip-hop. Fan favourites over overplayed radio staples. Original album versions."""

ROTATIONS: dict[str, dict[str, Any]] = {
    "candlelight": {
        **BASE,
        "name_template": "1 Intimate - Closer by Candlelight - Daily {date}",
        "taste_brief": CANDLELIGHT_TASTE_BRIEF,
    },
}


def config_for(rotation_id: str) -> dict[str, Any]:
    """The starting config of a rotation: its named defaults, or BASE with a plain name template
    and an empty taste brief for a rotation that only exists in the database."""
    if rotation_id in ROTATIONS:
        return ROTATIONS[rotation_id]
    return {**BASE, "name_template": f"{rotation_id} {{date}}", "taste_brief": ""}


# Fields rotation_config may change from chat. Everything else is structural and lives here.
EDITABLE: tuple[str, ...] = (
    "taste_brief",
    "name_template",
    "artist_cap",
    "max_pool_tracks_per_artist",
    "retention_days",
    "pool_floor",
    "lookahead_margin",
    "new_song_daily_until",
    "new_song_then_every_days",
    "position_rules",
    "track_count",
    "movements",
    "per_movement",
    "period_days",
    "exclusive",
    "weekend_skip_movements",
    "quarantine_playlist_id",
    "new_songs_per_run",
    "pool_playlist_id",
    "vintage_before",
    "vintage_max",
    "lang_max_pct",
    "order",
    "exclude_periods",
    "rested_periods",
    "cap_3_4_pct",
    "cap_3_5_pct",
    "min_fresh_pct",
    "retention_lists",
)
