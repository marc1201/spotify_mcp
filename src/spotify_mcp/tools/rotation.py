"""Daily rotation tools (Closer by Candlelight Daily): thin wrappers over RotationService, listed
in the order the scheduled morning run uses them. `rotation` defaults to 'candlelight'; dates are
YYYY-MM-DD in the rotation's time zone and default to today."""

from __future__ import annotations

from fastmcp import FastMCP

from ..rotation.service import get_service


def register(mcp: FastMCP) -> None:
    @mcp.tool
    async def rotation_status(rotation: str = "candlelight", date: str | None = None) -> dict:
        """Where the rotation stands: active/inactive pool size, last run date, run_exists_today,
        how many new songs are still due today (new_songs_due, with new_song_due true when it is
        above 0, new_song_reason, days_since_last_new), play-count
        min/max/spread, tracks per artist and artists_at_cap (skip those when picking a new song),
        languages of the active pool ('?' = not set), release_years_missing, the last run's
        relaxations, and the taste_brief to pick new songs by. global: the server-wide
        rest_days, how many active songs this pool shares with another pool, and how many of
        them rest today."""
        return await get_service().status(rotation, date)

    @mcp.tool
    async def library_check(
        uris: list[str], rotation: str = "candlelight", refresh: bool = False
    ) -> dict:
        """For each track: the owned playlists that already contain it (matched by id, ISRC, or
        normalized title + primary artist), whether it is in the rotation pool, and
        on_live_lists: the dated lists of other rotations still on Spotify that hold it (always
        current). The playlist index is refreshed every 12 hours; refresh=true rebuilds it now."""
        return await get_service().library_check(uris, rotation=rotation, refresh=refresh)

    @mcp.tool
    async def find_tracks(
        queries: list[dict], rotation: str | None = None, market: str | None = None
    ) -> dict:
        """Find up to 50 songs in one call: queries = [{"title": ..., "artist": ...}]. For each,
        match is the first result with the same title and artist (remaster and feat. suffixes
        ignored), alternatives are the other exact matches (pick the original album version), and
        with no exact match, candidates are the top results. Each match carries uri, album and
        release_date, other_pools (the rotations whose pool holds the song) and
        global_count_30d (its plays across rotations). With a rotation, each match also says
        in_pool, the owned playlists that hold it, and on_live_lists (other rotations' live
        dated lists). Use it to build or extend
        a pool instead of one search per song."""
        return await get_service().find_tracks(queries, rotation=rotation, market=market)

    @mcp.tool
    async def rotation_pool_add(
        uri: str,
        movement: int,
        note: str,
        rotation: str = "candlelight",
        debut: bool = True,
        allow_owned: bool = False,
        actor: str = "chat",
        lang: str | None = None,
    ) -> dict:
        """Add a new song to the pool. movement 1-4 = first spark, drawing in, deep heat, afterglow;
        note = one line on why it fits. Refuses a track already in the pool or on any owned playlist
        (unless allow_owned) and names where it was found. debut=true puts it in today's playlist,
        or in the rotation's next run if it has none today; debut=false keeps it out of today's
        list and lets it join from the next day. It starts at the pool's lowest play count.
        The result names other_pools holding the song and its global_count_30d, to inform only.
        lang: the language of the lyrics as an ISO 639-1 code ('en', 'fr'), for lang_max_pct; the
        release year is stored from Spotify. actor: who decided (e.g. scheduled-task)."""
        return await get_service().pool_add(
            rotation,
            uri,
            movement,
            note,
            debut=debut,
            allow_owned=allow_owned,
            actor=actor,
            lang=lang,
        )

    @mcp.tool
    async def rotation_generate(
        rotation: str = "candlelight",
        date: str | None = None,
        dry_run: bool = False,
        force: bool = False,
        exclude: list[str] | None = None,
        pin: list[dict] | None = None,
    ) -> dict:
        """Build the day's playlist: pick the tracks by the rotation rules, create the dated
        playlist, record the run, and unfollow daily playlists beyond retention. Returns playlist
        id/url, `public` as Spotify reports it (Spotify ignores the private flag for API-created
        playlists, so it is public unless made private in the app), the tracks in order with
        movement, bucket and gap, the rule report, any relaxations, and held_back (tracks kept
        out of this run, with the reason; "global rest: <rotation or list> <date>" for a shared
        song resting under rotation_global_config, counted in rule_report.global_rest with
        the list's highest global count). A second call for the same date returns the existing
        run unless force=true, which refills that date's playlist (same link; a new one only if
        it is gone) and replaces the date's records. dry_run=true only
        picks. For this run only, without touching the pool: exclude = track uris to leave out;
        pin = [{"position": 1 | "first" | "last", "uri": ...}] puts exact pool tracks at those
        slots, overriding the config's position rule there. Pass the same exclude and pin to the
        dry run and the real run, and they pick the same list."""
        return await get_service().generate(
            rotation, date, dry_run=dry_run, force=force, exclude=exclude, pin=pin
        )

    @mcp.tool
    async def rotation_pool_set_active(
        uri: str, active: bool, rotation: str = "candlelight", reason: str = "", actor: str = "chat"
    ) -> dict:
        """Veto a pool track (active=false) or restore it (active=true). Its history is kept, and
        the rotation's pool playlist, if set, follows."""
        return await get_service().pool_set_active(
            rotation, uri, active, reason=reason, actor=actor
        )

    @mcp.tool
    async def rotation_pool_list(
        rotation: str = "candlelight", active_only: bool = True, sort: str = "count"
    ) -> list:
        """The pool with play_count and last_played per track (this rotation), shared (active in
        another pool too) and global_count_30d (plays across rotations). sort: count (least played first),
        last_played, or movement."""
        return await get_service().pool_list(rotation, active_only=active_only, sort=sort)

    @mcp.tool
    async def rotation_history(rotation: str = "candlelight", days: int = 14) -> list:
        """Daily runs of the last `days` days, newest first: playlist id/name, relaxations, and each
        track with its uri, movement, bucket and gap at pick."""
        return await get_service().history(rotation, days=days)

    @mcp.tool(annotations={"destructiveHint": True})
    async def rotation_seed(
        playlist_ids: list[str],
        rotation: str = "candlelight",
        reset: bool = False,
        confirm: str = "",
        lang: str | None = None,
    ) -> dict:
        """Import the tracks of the given playlists (in volume order, Vol I first), spreading the
        movements evenly over each playlist (24 -> 6/6/6/6, 69 -> 18/17/17/17; one movement ->
        all 1). A rotation that does not exist yet is created from the defaults (name template
        "<rotation> {date}", empty taste brief); tune it with rotation_config afterwards.
        Re-running skips tracks already in the pool. reset=true wipes the pool and the run
        history first and needs confirm=<rotation name>; the config stays, a snapshot of the
        database is taken, and playlists on Spotify are not touched. lang (ISO 639-1, e.g. 'de')
        marks every imported track with that language; release years are stored from Spotify."""
        return await get_service().seed(
            rotation, playlist_ids, reset=reset, confirm=confirm, lang=lang
        )

    @mcp.tool
    async def rotation_pool_update(
        uri: str,
        rotation: str = "candlelight",
        movement: int | None = None,
        note: str | None = None,
        actor: str = "chat",
        lang: str | None = None,
    ) -> dict:
        """Change a pool track's movement, note and/or language (ISO 639-1; '' = unknown).
        Other fields stay."""
        return await get_service().pool_update(
            rotation, uri, movement=movement, note=note, actor=actor, lang=lang
        )

    @mcp.tool
    async def rotation_pool_replace(
        uri: str, new_uri: str, rotation: str = "candlelight", reason: str = "", actor: str = "chat"
    ) -> dict:
        """Swap a pool track's recording, e.g. a live take for the studio version: uri is the
        track in the pool, new_uri the recording to use instead. It must be the same song (the
        same title, remaster and live suffixes ignored, and one artist in common) and not in the
        pool yet. The song keeps its play history, movement, note, language and on/off state,
        and takes the new recording's title, artists, ISRC and release year; the pool playlist,
        if set, follows. Dated lists already on Spotify keep the old recording until retention
        removes them, and either recording counts as present there."""
        return await get_service().pool_replace(rotation, uri, new_uri, reason=reason, actor=actor)

    @mcp.tool
    async def rotation_pool_set_lang(
        uris: list[str], lang: str, rotation: str = "candlelight", actor: str = "chat"
    ) -> dict:
        """Set the language of up to 100 pool tracks at once: an ISO 639-1 code ('en', 'fr'), or
        '' for unknown. Used by lang_max_pct and counted in rotation_status's languages."""
        return await get_service().pool_set_lang(rotation, uris, lang, actor=actor)

    @mcp.tool
    async def rotation_pool_enrich(rotation: str = "candlelight", limit: int = 50) -> dict:
        """Look up the release year of up to `limit` (max 50) pool tracks that have none yet,
        one Spotify call each. The server paces them (about 20 s for 50) and runs one call at a
        time across rotations, so call it for one rotation after another, never in parallel.
        Returns filled, unknown, not_found and how many are left; call it again until left is 0.
        If the result has `rate_limited`, Spotify is blocking track lookups: what was filled is
        kept, so stop and call again after its `until`. Needed once for pools seeded before
        years were stored."""
        return await get_service().pool_enrich(rotation, limit=limit)

    @mcp.tool(annotations={"destructiveHint": True})
    async def rotation_delete(rotation: str, confirm: str = "") -> dict:
        """Delete a rotation: its config, pool, run history and events. Two steps: called
        without confirm it only reports the row counts and the exact confirm token; called with
        that token it snapshots the database and deletes. Playlists on Spotify are left alone."""
        return await get_service().delete(rotation, confirm=confirm)

    @mcp.tool
    async def rotation_config(
        rotation: str = "candlelight",
        taste_brief: str | None = None,
        name_template: str | None = None,
        artist_cap: int | None = None,
        max_pool_tracks_per_artist: int | None = None,
        retention_days: int | None = None,
        pool_floor: int | None = None,
        lookahead_margin: int | None = None,
        new_song_daily_until: str | None = None,
        new_song_then_every_days: int | None = None,
        position_rules: list[dict] | None = None,
        track_count: int | None = None,
        movements: int | None = None,
        per_movement: int | None = None,
        period_days: int | None = None,
        exclusive: bool | None = None,
        weekend_skip_movements: list[int] | None = None,
        quarantine_playlist_id: str | None = None,
        new_songs_per_run: int | None = None,
        pool_playlist_id: str | None = None,
        vintage_before: int | None = None,
        vintage_max: int | None = None,
        lang_max_pct: dict[str, int] | None = None,
        order: str | None = None,
        exclude_periods: int | None = None,
        rested_periods: int | None = None,
        cap_3_4_pct: int | None = None,
        cap_3_5_pct: int | None = None,
        min_fresh_pct: int | None = None,
        retention_lists: int | None = None,
    ) -> dict:
        """Read the rotation's config, or change the given fields (the rest stay).
        Shape: track_count (max 100), movements and per_movement (movements x per_movement =
        track_count; movements=1 means no arc and the tracks' movements are ignored).
        period_days: 1 daily, 7 weekly; the gap rules count in periods, while retention_days and
        new_song_then_every_days stay in days. The gap rules: exclude_periods (R1, default 2), a
        song sits out that many periods after a list, never relaxed; cap_3_4_pct (R2, default
        20) and cap_3_5_pct (R3, default 50), at most that share of the list from the first two
        and the first three periods after that (gaps 3-4 and 3-5 by default); min_fresh_pct (R4,
        default 20), at least that share rested: not played for rested_periods (default 8, at
        least exclude_periods + 5) or never. Retention: retention_days unfollows dated lists
        older than that many days; retention_lists=N instead keeps the lists of the newest N
        runs (0 goes back to days). The newest list always stays. name_template takes date
        tokens: {date} (2026-10-18), {dd} {mm} {yy} {yyyy}, or {date:<strftime>}.
        position_rules pins slots to
        an artist already in the pool, e.g. [{"position": "first", "artist": "Sade",
        "movements": [1, 2]}]; position is 1-based or 'first'/'last', movements (optional) are
        where the track may come from; pass [] to clear. new_song_daily_until is YYYY-MM-DD.
        exclusive=true: this rotation never picks a song that is on another rotation's dated list
        still on Spotify (held back for that run, reported in held_back), and rotation_pool_add
        refuses such a song. weekend_skip_movements: movements left out on Saturdays and Sundays,
        the list keeping its length over the rest (e.g. [4] turns 4 x 6 into 3 x 8); [] clears.
        quarantine_playlist_id (one of your playlists; "" turns it off): before each pick, a song
        you removed in the app from one of this rotation's dated lists still on Spotify is
        switched off in the pool and added to that playlist (a dry run only reports it).
        new_songs_per_run: how many new songs a due day takes (1-10). pool_playlist_id (one of
        your playlists; "" turns it off): kept in step with the active pool, songs added or
        switched on are added, songs switched off or quarantined are removed. Caps per list:
        at most vintage_max tracks released before the year vintage_before (0 clears), and
        lang_max_pct, e.g. {"fr": 30, "en": 70}, at most that share per language ({} clears);
        tracks with no year or language are not counted, and the caps are relaxed (logged) only
        when they alone would leave the list short. order: "shuffle" (default) varies the order
        inside each movement every day, the same for a dry run and the real run, and the first
        slot no position rule holds avoids the artists that opened the last 7 lists; "source"
        keeps the pool's order. Changes apply from the next run."""
        return await get_service().config(
            rotation,
            taste_brief=taste_brief,
            name_template=name_template,
            artist_cap=artist_cap,
            max_pool_tracks_per_artist=max_pool_tracks_per_artist,
            retention_days=retention_days,
            pool_floor=pool_floor,
            lookahead_margin=lookahead_margin,
            new_song_daily_until=new_song_daily_until,
            new_song_then_every_days=new_song_then_every_days,
            position_rules=position_rules,
            track_count=track_count,
            movements=movements,
            per_movement=per_movement,
            period_days=period_days,
            exclusive=exclusive,
            weekend_skip_movements=weekend_skip_movements,
            quarantine_playlist_id=quarantine_playlist_id,
            new_songs_per_run=new_songs_per_run,
            pool_playlist_id=pool_playlist_id,
            vintage_before=vintage_before,
            vintage_max=vintage_max,
            lang_max_pct=lang_max_pct,
            order=order,
            exclude_periods=exclude_periods,
            rested_periods=rested_periods,
            cap_3_4_pct=cap_3_4_pct,
            cap_3_5_pct=cap_3_5_pct,
            min_fresh_pct=min_fresh_pct,
            retention_lists=retention_lists,
        )

    @mcp.tool
    async def rotation_global_config(global_rest_days: int | None = None) -> dict:
        """Read or change the server-wide rotation settings, the same for every rotation.
        global_rest_days: a song active in two or more pools rests this many days after any
        rotation's dated list held it, whichever rotation played it, before any rotation picks
        it again (9: back on day 10 at the earliest; at most 3 plays in 30 days). 0, the
        default, turns it off. It comes on top of each rotation's own rules and is never
        relaxed: a pool that runs short gives a shorter list. An explicit pin plays anyway and
        is reported; artist position rules respect the rest. Songs in one pool are not
        affected. Changes apply from the next run."""
        return await get_service().global_config(global_rest_days=global_rest_days)

    @mcp.tool
    async def rotation_global_counts(
        days: int = 30, shared_only: bool = False, limit: int = 100
    ) -> dict:
        """Every pool song with its plays across all rotations in the last `days` days (one play
        = placed on a dated list, or on a counted hand-built list): the pools holding it (active
        or off), plays per rotation or list, total, last_play, and for a resting shared song
        resting_until and free_from. One song even where pools hold different track ids of it
        (same id, ISRC, or title plus one artist). Most played first; shared_only lists the
        songs active in two or more pools. Reads the store only, no Spotify calls."""
        return await get_service().global_counts(days=days, shared_only=shared_only, limit=limit)

    @mcp.tool
    async def rotation_count_playlist(playlist_id: str, date: str) -> dict:
        """Count a hand-built playlist of yours in the global counts as played on `date`
        (YYYY-MM-DD, not in the future): each track on it gets one play, which the global rest
        and rotation_global_counts see, as plays by "list <playlist name>". At most 200 tracks.
        A second call for the same playlist changes nothing. A rotation's dated list is
        refused: its run counts it already."""
        return await get_service().count_playlist(playlist_id, date)
