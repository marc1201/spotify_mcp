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

The three reviewers in `.claude/agents/` carry this project's commands and invariants, and they take
precedence over the shared reviewers of the same name.
