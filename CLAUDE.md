# CLAUDE.md

spotify-mcp is a private, single-user Spotify MCP server, used as a claude.ai custom connector. One
Spotify login authenticates the connector and authorizes the Spotify API. The shared rules in
`~/.claude/CLAUDE.md` apply here. This file adds what is specific to this project.

## Stack

- Python, FastMCP (`OAuthProxy` wrapping Spotify), httpx and uvicorn. Code in `src/spotify_mcp/`,
  tests in `tests/`.
- `README.md` covers the architecture, the daily rotation and the Spotify restrictions.
  `SECURITY.md` lists the security-sensitive surface.

## What runs live

The server runs as the system user `spotify` from a root-owned release in
`/opt/spotify-mcp/current`, on the unix socket `/run/spotify-mcp/server.sock`. Its system units are
kept in `1201-assistant/systemd/system/`, and its secrets are systemd credentials. `scripts/up.sh`,
the gpg secrets and the `systemd --user` units describe the install before the 2026-10-19 cutover.
Do not use them on this box.

## How it ships

This is a service on the box, so a push alone deploys nothing.

1. With the gates green, commit and `git push origin HEAD:main`.
2. `sudo -n svc-deploy spotify-mcp <40-hex commit>` from a window, as a command of its own, with the
   hash from `git rev-parse HEAD`.
3. `sudo -n svc-deploy logs spotify-mcp --lines 50 --since -5m` reads the journal.
   `sudo -n svc-deploy rollback spotify-mcp` goes back one release.

A system Python change empties the venv. The current hash is refused, so the redeploy takes a new
commit.

## Gates

The shared reviewers read this section. The project keeps no reviewer of its own in
`.claude/agents/`, because a file there would shadow the shared reviewer of the same name and
whatever the shared rules add later.

### Commands for `qa`

From the repository root. There is no Actions workflow, so the local run is the evidence.

1. `.venv/bin/ruff check src tests scripts`
2. `.venv/bin/ruff format --check src tests scripts`
3. Tool registration, which prints the tool count (62 today):
   `.venv/bin/python -c 'import asyncio; from fastmcp import FastMCP; from spotify_mcp.tools import register_all; m = FastMCP("qa"); register_all(m); print(len(asyncio.run(m.get_tools())))'`
4. `.venv/bin/pytest -q`
5. Only when `server.py`, `auth.py`, `settings.py` or `client.py` changed: start the server with
   dummy values on a socket in a temporary directory, probe it and stop it. Expect `200`, `401` and
   the issuer `https://mcp.example.com/`.
   ```bash
   D="$(mktemp -d)"; U=(--unix-socket "$D/s.sock")
   SPOTIFY_CLIENT_ID=dummy SPOTIFY_CLIENT_SECRET=dummy SPOTIFY_FASTMCP_JWT_KEY="$(openssl rand -base64 32)" \
     BASE_URL=https://mcp.example.com SPOTIFY_MCP_SOCKET="$D/s.sock" .venv/bin/python -m spotify_mcp >"$D/log" 2>&1 &
   SRV=$!; trap 'kill "$SRV" 2>/dev/null; rm -rf "$D"' EXIT
   curl -s "${U[@]}" --retry 25 --retry-all-errors --retry-delay 1 -o /dev/null http://x/healthz
   curl -s "${U[@]}" -o /dev/null -w 'health %{http_code}\n' http://x/healthz
   curl -s "${U[@]}" -o /dev/null -w 'mcp %{http_code}\n' -X POST http://x/mcp
   curl -s "${U[@]}" http://x/.well-known/oauth-authorization-server \
     | .venv/bin/python -c 'import json,sys; print("issuer", json.load(sys.stdin)["issuer"])'
   ```
   Run it as one script: the trap stops the server and removes the directory when it ends.

A change to the tool surface bumps the version in `pyproject.toml` and `__version__` in
`src/spotify_mcp/__init__.py` together: claude.ai caches a connector's tool list by it.

### Invariants for `security-reviewer`

- **OAuth (`server.py`).** `base_url` and `issuer_url` are `BASE_URL`, an `https://` origin.
  `allowed_client_redirect_uris` is exactly the claude.ai and claude.com `auth_callback` URIs.
  `forward_pkce=True`. `redirect_path` is `/auth/callback`, as registered in the Spotify dashboard.
  `jwt_signing_key` comes from the `SPOTIFY_FASTMCP_JWT_KEY` credential, never generated at boot or
  written in code.
- **Scopes.** `SPOTIFY_SCOPES` in `auth.py` is the consent surface. `user-read-email` stays out.
- **Token verifier (`auth.py`).** No `AccessToken` without a 200 from `/v1/me`. The allowlist
  `SPOTIFY_ALLOWED_USER_IDS` applies to the Spotify user `id`, never the email. The cache is keyed
  by a hash of the token. A good result is cached for 120 seconds and a negative one for at most
  15, so revocation takes effect within two minutes. The live
  environment file sets `SPOTIFY_ALLOWED_USER_IDS` to the owner's Spotify id: left empty, it admits
  any user the Spotify app allows, and the server only logs a warning at start.
- **The user's Spotify token** is taken per request from `get_access_token()`. It is never stored on
  the client, in a global, in the rotation store or in a log, and never returned in a tool result.
- **Requests (`client.py`).** Every request goes to `https://api.spotify.com/`, and any absolute URL
  passed as a path passes `_assert_spotify_url`. Nothing from a caller reaches a path or a
  `spotify:` URI unchecked: an id or URI passes `parse_id`, a URI is rebuilt by `spotify_uri` and
  never passed through, and an item type must be one of a fixed set. Other caller strings, such as
  a market or a search type, go only into query values or JSON bodies, which httpx encodes.
- **Credentials.** `settings.py` reads `$CREDENTIALS_DIRECTORY/<name>` for a name matching
  `NAME_RE`, and otherwise the environment names that `CREDENTIALS` maps it to. No value appears
  in an exception, a log or stdout. `scripts/run-tunnel.sh` gives cloudflared the tunnel token as a
  file path under systemd credentials, or as `TUNNEL_TOKEN` in the environment off the box, and
  never on argv (`--token`).
- **The off-box scripts.** No `set -x` or `bash -x` in any script under `scripts/`. `secrets.sh`
  `eval`s only gpg-decrypted content. `cf-provision.sh` passes `CF_API_TOKEN` through the
  `--config` FIFO built with the printf builtin, never as a `-H` argument. `config.env` holds only
  non-secret values, never the client secret, the JWT key or the tunnel token, and the scripts
  source it as shell: a change to what sources it, or to what it may hold, is reviewed as such.
- **Listening (`server.bind_kwargs`).** Socket activation on fd 3, a unix socket, or `127.0.0.1`;
  never `0.0.0.0`. With `LISTEN_FDS` set it never falls back to a port. `/healthz` returns only its
  status and the service name.
- **Rotation store (`rotation/store.py`).** Every statement is parameterized. The path comes from
  `ROTATION_DB` or the default. The file is 0600, or 0660 in a setgid directory, never
  world-readable, and holds nothing secret. `/data/`, the `*.db` files, the secret files and
  `config.env` stay in `.gitignore`.
- **Dependencies.** `fastmcp` stays pinned `<3`. The release builds from `uv.lock` with
  `uv sync --frozen`, so a dependency change updates it in the same commit.
- The live units are in `1201-assistant/systemd/system/` and are reviewed there. `systemd/` here
  holds the units for running it off the box.

### Single sources of truth for `dedup-reviewer`

- The regime vocabulary lives in `regime.py`, the routing on it in `client.py`. Tools never branch
  on the regime and never build HTTP: each calls a `SpotifyClient` method through `get_client()`.
- HTTP, the auth header, retries and error normalization: `client._request` and the `_api`
  decorator. Error classification: `errors.py`. Output trimming: `models.py`. Credential lookup:
  `settings.py`. The listening choice: `server.bind_kwargs`. The gpg idiom off the box:
  `scripts/secrets.sh`.
- Rotation: `tools/rotation.py` stays thin and calls `rotation/service.py` (operations, dates,
  naming, retention), which uses `rotation/store.py` (all SQL, no Spotify or FastMCP import),
  `rotation/engine.py` (pure selection, no I/O), `rotation/songs.py` (pure: which entries are
  one song, `norm_text` and `norm_key`, and each song's plays across rotations) and
  `SpotifyClient` for every Spotify call.
- The small FULL-versus-RESTRICTED `if` in the library and follow methods is the documented pattern,
  not duplication.
