# spotify-mcp

A private, full-feature **Spotify MCP server** for use as a **claude.ai custom connector**. Runs on
the VPS, exposed at `https://mcp.example.com/mcp` via a Cloudflare Tunnel. One Spotify login both
authenticates the connector and authorizes the Spotify API (FastMCP `OAuthProxy` wrapping Spotify).

## Vibe-coding disclaimer

Full disclosure: this was **vibe-coded** — designed and written end-to-end by **Claude** (Anthropic's
Claude Code, Opus 4.8) under human direction, not hand-typed by a person. The usual caveat applies:
**review it before you trust it** (especially the auth and secret-handling paths), and treat it as a
personal, single-user tool rather than audited production software.

It wasn't unchecked, though. The build ran behind explicit quality gates. Their commands and the
invariants they protect are in the `## Gates` section of `CLAUDE.md`. The reviewer agents that read
it are now shared across the owner's projects; the versions used for the build are in this
repository's history under `.claude/agents/`.

- **`security-reviewer`** — audited secret hygiene (nothing secret on argv/stdout, the gpg idiom, no
  `set -x`) and OAuth/connector security (base_url/issuer correctness, pinned redirect URIs, PKCE,
  127.0.0.1-only bind, SSRF guard on pagination). Its findings were applied — a path-traversal guard
  on Spotify IDs, hashing the token-cache key, a KEY-injection guard in `set-secret.sh`, scope trimming.
- **`qa`** — `ruff` lint + format, an import / tool-registration smoke (all tools), `pytest`, and a
  server boot-and-probe (401 + full OAuth discovery on a throwaway port).
- **`dedup-reviewer`** — duplication review; applied the consolidations it found, kept the rest.

Beyond the agents: Spotify's API behaviour (including the Feb-2026 dev-mode restrictions) and the
FastMCP auth surface were verified against primary sources / introspected on the pinned version
*before* coding; there are unit tests for the security-critical ID parsing and the response
normalizers; and the OAuth handshake was verified end-to-end against the live endpoint.

None of this makes AI-written code infallible — it just means it was held to a bar. Audit accordingly.

## Architecture

```
claude.ai ──OAuth(DCR+PKCE)──▶ mcp.example.com/mcp ──OAuthProxy──▶ accounts.spotify.com (login+consent)
   (holds FastMCP JWT)               │ (holds Spotify tokens, auto-refreshes)
   tool calls ─────────────────────▶ ┘ ──Bearer Spotify token──▶ api.spotify.com/v1/*
```

- **Server:** Python + FastMCP (`>=2.14,<3`), uvicorn on a unix socket from systemd on the VPS, or
  on `127.0.0.1:8080` off the box. Either way it is reachable only through the tunnel.
- **62 tools:** playback, queue, devices, search/lookup, playlists, library, follow, profile, top items,
  and the daily rotation (below).
- **Regime auto-detect:** Spotify's 2026 dev-mode split (FULL vs RESTRICTED endpoint sets) is detected
  on first authenticated call; library/follow/playlist paths route automatically. FULL-only tools
  (`get_items_batch`, `artist_top_tracks`, `get_user_profile`, `browse`) return a clear message on
  restricted apps.

## Restricted dev-mode notes

This app runs in Spotify's **restricted** 2026 dev-mode regime (auto-detected on the first
authenticated call). The server routes to the consolidated endpoints and the request shapes the
current Web API reference specifies — several of which differ non-obviously from the classic API.
Every endpoint was audited against the 2026 reference; the verified restricted shapes are:

| Operation | Restricted request |
|---|---|
| Add playlist items | `POST /playlists/{id}/items` — body `{"uris":[...]}` |
| Remove playlist items | `DELETE /playlists/{id}/items` — body `{"items":[{"uri":...}]}` (key renamed from `tracks`) |
| Reorder playlist items | `PUT /playlists/{id}/items` — body `{range_start, insert_before, range_length}` |
| Create playlist | `POST /me/playlists` |
| Save/remove library, follow/unfollow | `PUT`/`DELETE /me/library` — `uris` as a **comma-separated query param** (max 40), not a body |
| Check saved / following | `GET /me/library/contains?uris=…` |
| Search | `limit` capped at 10 |

Full-access-only tools (`get_items_batch`, `artist_top_tracks`, `get_user_profile`, `browse`) return a
clear "unavailable on restricted apps" message. The HTTP client logs `method/path/body/response` on any
Spotify error (in the service's journal), and `tests/` pins these request shapes per regime.

## Daily rotation (Closer by Candlelight Daily)

A small rotation engine builds a 24-track playlist every morning from a stored song pool,
following six rules (no repeats from the last two days, caps on recently played tracks, a rested
minimum, one new song a day until the end of 2026 and then weekly, equal distribution; the first
four are set per rotation with `exclude_periods`, `cap_3_4_pct`, `cap_3_5_pct`, `min_fresh_pct`
and `rested_periods`) plus the
Candlelight structure: four movements of six, at most three tracks per artist, never the same
artist twice in a row. Inside each movement the order changes every day (a shuffle seeded by
rotation and date, so a dry run and the real run agree), and the first slot no position rule holds
avoids the artists that opened the last 7 lists; `order: "source"` keeps the pool's order. The spec and rule definitions live in Marc's requirements doc; the picking
algorithm is `rotation/engine.py`, a port of the reference `rotation_v2.py`.

A second rotation is a seed plus a config: `rotation_seed(rotation="wehmut", playlist_ids=[...])`, then
`rotation_config(rotation="wehmut", track_count=12, movements=1, period_days=7, ...)`. With gaps counted
in periods, a pool needs roughly five times the playlist length so two excluded periods never leave
the list short.

Layering: `tools/rotation.py` (thin) → `rotation/service.py` (the operations) → `rotation/store.py`
(sqlite, `ROTATION_DB`, default `data/rotation.db`) + `rotation/engine.py` (pure selection) + the
`SpotifyClient` for every Spotify call. `daily_tracks` is the source of truth: play counts and gaps
are derived from it, dry runs are never stored, and a day's records are written in one transaction
after Spotify succeeded.

| Tool | Purpose |
|---|---|
| `rotation_status` | pool size, last run, `run_exists_today`, `new_songs_due` (a count) + why, play-count spread, artists at the pool cap, the pool's languages, `release_years_missing`, `taste_brief` |
| `library_check` | which owned playlists already hold a track (id, ISRC, or normalized title + artist), whether it is in the pool, and `on_live_lists` (other rotations' dated lists still on Spotify, always current); the playlists come from a 12-hour index |
| `find_tracks` | up to 50 `{title, artist}` songs in one call: the exact match (remaster and feat. suffixes ignored), alternatives, or candidates; with a rotation also `in_pool`, owned playlists and `on_live_lists` |
| `rotation_pool_add` | add a new song with a movement and a note; refuses duplicates and tracks already on an owned playlist |
| `rotation_generate` | quarantine removed songs (if set up), pick, create the dated playlist, record the run, apply retention; idempotent per date, `force` refills the date's playlist (same link), `dry_run` only picks. For one run: `exclude` uris, `pin` exact tracks to slots. `held_back` says what sat out and why |
| `rotation_pool_set_active` | veto or restore a track (history kept) |
| `rotation_pool_list`, `rotation_history` | the pool with counts; the last N runs with buckets |
| `rotation_seed` | import from playlists, movements spread evenly over each; `reset` wipes pool and history first |
| `rotation_pool_set_lang`, `rotation_pool_enrich` | set the language of up to 100 tracks; look up missing release years, 50 per call, paced and one call at a time across rotations, stopping with `rate_limited` when Spotify blocks lookups |
| `rotation_pool_replace` | swap a track's recording for another of the same song (a live take for the studio one): play history, movement, note, language and state stay; dated lists already on Spotify keep the old recording until retention, and either counts as present there |
| `rotation_pool_update`, `rotation_delete` | change a track's movement, note or language; delete a whole rotation (two steps: the first call returns the confirm token). Reset and delete snapshot the database first (`data/rotation.<stamp>.<op>.bak.db`) and leave the rotation's playlists on Spotify, which retention then no longer tracks |
| `rotation_config` | read or change the shape (track_count, movements, per_movement), period_days (1 daily, 7 weekly: gap rules count in periods), the gap rules (`exclude_periods`: R1's rest window, default 2; `cap_3_4_pct` and `cap_3_5_pct`: R2 and R3 on the two and three periods after it; `min_fresh_pct` and `rested_periods`: R4, at least that share unplayed for that many periods, default 20% and 8), taste brief, name template (`{date}`, `{dd}.{mm}.`), artist cap, retention (`retention_days`, or `retention_lists`: the newest N lists), pool floor, new-song schedule and `new_songs_per_run`, position rules such as first and last slot by Sade, `exclusive` (no song shared with another rotation's live list), `weekend_skip_movements`, `quarantine_playlist_id`, `pool_playlist_id`, the caps per list `vintage_before`/`vintage_max` and `lang_max_pct`, and `order` (`shuffle` or `source`) |
| `rotation_global_config`, `rotation_global_counts`, `rotation_count_playlist` | server-wide, for songs in two or more pools: `global_rest_days` (default 0, off) rests such a song after any rotation's list held it, before any rotation picks it again (held back as `global rest: <rotation> <date>`; a pin overrides it); every song's plays across rotations with its pools, last play and the day it is free again (store only, no Spotify call); count a hand-built list once as played on a date. One song is one track id, ISRC, or title plus one artist, so pools holding different ids of it share one count |

The global counts need no ledger of their own: `daily_tracks` already holds one row per track on
every real run's list, kept through retention, vetoes and quarantine, replaced by a forced run
and never written by a dry run. A rotation reset or delete takes its plays out of the counts too.

Setup, once, from any chat with the connector: `rotation_seed` with the six volume playlist ids in
order (Vol I first), then `rotation_pool_set_active(false)` for any track to leave out, then
`rotation_generate(dry_run=true)` to see the first day. The scheduled task below does the rest.

**Privacy.** The daily playlists come out public. SMCP sends `public: false` on create and again on
update, but Spotify ignores the field for API-created playlists: the Web API's `public` only ever
meant "published on the profile", the apps' real private state was never exposed to the API, and even
the profile flag is widely reported as dropped on write (community threads since 2022, confirmed here on
2026-10-18 with `scripts/probe-playlist-privacy.py`, a manual diagnostic that prints only status codes
and flags). `rotation_generate` therefore reports `public` as Spotify reads it back. To make a daily
playlist private, do it in the Spotify app; or keep one app-private playlist and refill it.

The sqlite file is the only copy of the history. On the VPS it is
`/var/lib/spotify-mcp/data/rotation.db`, private to the service user. Read it through the rotation
tools, never from a shell: a database in WAL mode gets its `-wal` and `-shm` files from whoever opens
it first, even to read, and the service then cannot write to them. Reset and delete snapshot it
next to itself first. Off the box, copy it now and then:
`.venv/bin/python -c "import sqlite3; sqlite3.connect('data/rotation.db').backup(sqlite3.connect('data/rotation.bak.db'))"`.

### Scheduled task

A claude.ai scheduled task at 06:50 Lisbon (`CRON_TZ=Europe/Lisbon 50 6 * * *`) with the SMCP
connector. In that environment the tools are named `mcp__SMCP__<tool>`. The task reads catalog
text it does not control, so restrict its allowed tools to `me`, `search`, `library_check` and the
`rotation_*` tools; it needs nothing else. Prompt:

```
Daily Closer by Candlelight. Load the SMCP tools with ToolSearch first; they are named mcp__SMCP__<tool>.
Use only these tools: me, search, library_check, rotation_status, rotation_pool_add, rotation_generate.

1. Call me. If it fails, stop and report: "SMCP needs re-authorization, today's Candlelight playlist was not created."
2. Call rotation_status with rotation "candlelight". If run_exists_today is true, stop and report that today's
   playlist already exists.
3. If new_song_due is true, add one new song:
   - Pick a track that fits taste_brief exactly, in its original album version, by an artist that is not in
     artists_at_cap. Find it with search (types ["track"]) and use the track uri from the result.
   - Call library_check with that uri. If in_pool is true or playlists is not empty, pick a different track.
   - Call rotation_pool_add with the uri, movement 1-4 (1 first spark, 2 drawing in, 3 deep heat, 4 afterglow),
     a one-line note on why it fits, and actor "scheduled-task".
   - If three candidates in a row are refused, skip the new song and say so in the report.
4. Call rotation_generate with rotation "candlelight" and no other arguments.
5. Report in at most four lines: the playlist name and url; the new song as "Artist - Title: note" or
   "no new song"; relaxations, or "no relaxations"; and a last line "Needs attention: yes" only if a step
   failed, a relaxation was logged, or no new song could be added, otherwise "Needs attention: no".
   Plain text, no em dashes, no emojis, no tables.
```

## One-time setup

1. **Spotify app** (developer.spotify.com → your app → Settings):
   - Add Redirect URI **exactly**: `https://mcp.example.com/auth/callback`
   - Copy the **Client ID** into `config.env` (`SPOTIFY_CLIENT_ID=`). It is not a secret.
   - You (Premium) are the app owner; dev mode allows up to 5 allowlisted users.

2. **Secrets** (gpg-encrypted to `you@example.com`, never echoed):
   ```bash
   scripts/set-secret.sh SPOTIFY_CLIENT_SECRET     # paste the dashboard secret (hidden input)
   scripts/set-secret.sh FASTMCP_JWT_KEY           # paste a long random string (openssl rand -base64 48)
   scripts/set-secret.sh CF_TUNNEL_TOKEN           # the Cloudflare tunnel token (step 3)
   ```

3. **Cloudflare Tunnel** (remotely-managed, token model):
   - Create a tunnel (dashboard: Zero Trust → Networks → Tunnels → Create; or `scripts/cf-provision.sh`
     with an API token). Add public hostname `mcp.example.com` → `http://localhost:8080`.
   - Store its token via `set-secret.sh CF_TUNNEL_TOKEN`.
   - `cloudflared` is a rootless static binary in `~/.local/bin`.

4. **systemd --user services:**
   ```bash
   loginctl enable-linger "$USER"          # one-time; survives logout/reboot (may need sudo)
   mkdir -p ~/.config/systemd/user
   ln -sf ~/projects/spotify_mcp/systemd/spotify-mcp.service    ~/.config/systemd/user/
   ln -sf ~/projects/spotify_mcp/systemd/spotify-tunnel.service ~/.config/systemd/user/
   systemctl --user daemon-reload
   systemctl --user enable spotify-mcp.service spotify-tunnel.service
   scripts/up.sh                            # warms gpg-agent, starts both
   ```

## On the VPS since the 2026-10-19 cutover

The server runs as the system user `spotify` from a root-owned release (`/opt/spotify-mcp/current`,
built by `uv sync --frozen --no-dev` on the VPS's `/usr/bin/python3`), listens on the unix socket
`/run/spotify-mcp/server.sock`, and its units are the *system* units `spotify-mcp.socket`,
`spotify-mcp.service` and `spotify-tunnel.service`, kept in `1201-assistant/systemd/system/`
(`access-boundaries` design, step 1b). Secrets are systemd credentials. Deploy = push the commit
to `main` (`git push origin HEAD:main`, no pull request), then
`sudo -n svc-deploy spotify-mcp <40-hex commit hash>` inside an open window; back with
`sudo -n svc-deploy rollback spotify-mcp`. Logs: `sudo -n svc-deploy logs spotify-mcp`. A system
Python change (Ubuntu 26.04 moved it to 3.14 on 2026-10-19) empties the venv — redeploy; the
current hash is refused, so it takes a new commit. Steps 2–4 above, "Day-to-day" below and the
gpg parts of "Security notes" describe the pre-cutover `systemd --user` install.

## Day-to-day

- `scripts/up.sh` — warm gpg-agent + (re)start both services. **Run this after a reboot** (a cold
  gpg-agent can't decrypt the secrets unattended — by design; no passphrase is stored).
- `scripts/down.sh` — stop both.
- Logs: `journalctl --user -u spotify-mcp -f` and `... -u spotify-tunnel -f`.

## Connect in claude.ai

Settings → Connectors → **Add custom connector** → URL `https://mcp.example.com/mcp` → Connect → log in
to Spotify + consent once. Works from web, desktop, and the iOS app afterward.

## Verify

```bash
curl -s https://mcp.example.com/healthz
curl -s -o /dev/null -w '%{http_code}\n' -X POST https://mcp.example.com/mcp        # 401
curl -s https://mcp.example.com/.well-known/oauth-authorization-server | jq .issuer  # https://mcp.example.com/
```
All advertised OAuth URLs must be `https://mcp.example.com` — never `http`, `127.0.0.1`, or `:8080`.

## Security notes

- On the VPS, secrets are encrypted systemd credentials that the server and the tunnel read as
  files. Off the box they live only in `secrets.env.gpg` (asymmetric to your key) and are decrypted
  transiently into the service env. Either way nothing secret is written in plaintext, passed on
  argv, or printed. No `set -x` in secret-touching scripts.
- uvicorn listens on a systemd-provided unix socket on the VPS, or `127.0.0.1` off the box, never
  on a public interface; the public surface is the Cloudflare-fronted HTTPS tunnel.
- The connector is gated by Spotify login + an optional `SPOTIFY_ALLOWED_USER_IDS` allowlist (lock it
  to your own Spotify user id after the first `me` call) + Spotify dev-mode's 5-user cap.

See [SECURITY.md](SECURITY.md) for the security policy and how to report issues.

## License

[MIT](LICENSE) © 2026 marc1201.
