# Security Policy

This is a personal, single-user hobby project (see the *Vibe-coding disclaimer* in the README). It is
**not** audited production software and ships with no warranty or response-time guarantee. Run it at
your own risk, and review the auth and secret-handling paths before trusting it.

## Reporting a vulnerability

Please report security issues **privately** — do not open a public issue for them.

- Preferred: GitHub **private vulnerability reporting** — the repository's *Security* tab →
  *Report a vulnerability*. (If it isn't enabled, the owner can turn it on under
  *Settings → Code security and analysis → Private vulnerability reporting*.)

Reports are acknowledged on a best-effort basis; as a hobby project there is no SLA.

## What to look at (security-sensitive surface)

- **OAuth & tokens** — `src/spotify_mcp/server.py`, `src/spotify_mcp/auth.py`: connector auth via
  FastMCP `OAuthProxy`, the Spotify-user allowlist (`SPOTIFY_ALLOWED_USER_IDS`), and token-cache
  behaviour (cached by a hash of the token, short TTL).
- **Secret handling** — on the VPS, `src/spotify_mcp/settings.py` reads the systemd credentials from
  `$CREDENTIALS_DIRECTORY` and `scripts/run-tunnel.sh` hands cloudflared its token as a file path.
  Off the box, `scripts/secrets.sh`, `scripts/set-secret.sh` and `scripts/cf-provision.sh` decrypt
  gpg on source. Either way nothing secret goes on argv or stdout, and no secret-touching script
  uses `set -x`.
- **Request building** — `src/spotify_mcp/client.py`: the SSRF guard on paginated `next` URLs and the
  Spotify-ID validation that blocks path traversal.
- **Rotation store** — `src/spotify_mcp/rotation/store.py`: parameterized SQL only, and a database
  file that is never world-readable.

The invariants behind these checks are listed in the `## Gates` section of `CLAUDE.md`, and the
owner's security reviewer checks every change against them.

## Good to know

- On the VPS, secrets are encrypted systemd credentials (`LoadCredentialEncrypted=`, one explicit
  name each), loaded only into the unit that needs them. Off the box they live in a gpg-encrypted
  `secrets.env.gpg` (never committed). No credentials are present in the git history.
- On the VPS, the server listens only on a unix socket that systemd hands it, and its unit denies
  binding any port. Off the box it binds `127.0.0.1`. Either way the public surface is solely the
  Cloudflare Tunnel (HTTPS).
- The connector authenticates the **Spotify** identity, not a Claude account — access is gated by the
  Spotify login plus the optional user-id allowlist plus Spotify dev-mode's own allowlist.
