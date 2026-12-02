# CLAUDE.md

## Shared server (owner rule, 2026-11-29, D-157)

The server is shared with the owner's Coach backend (its public domain is not
recorded here because this repository is public). Caddy must stay on (it serves
the Coach backend), and SSH must stay at `PermitRootLogin prohibit-password`.
Never change Caddy, ufw, SSH settings, `/etc/coach-backend`, `/opt/coach-backend`
or the coach-backend services. Host port 8000 belongs to the Coach backend.

BLASTRADIUS never binds host port 8000: the gateway's port 8000 is inside its
container and is not published. Published ports are all on 127.0.0.1 (D-077).

## Commits (owner rule, 2026-12-02)

Never add `Co-Authored-By: Claude` or `Claude-Session` trailers to commit
messages in this repository, on any branch.
