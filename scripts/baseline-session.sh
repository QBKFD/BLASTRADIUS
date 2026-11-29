#!/usr/bin/env bash
# One baseline session (D-102, D-156) under the server lock:
#   scripts/baseline-session.sh <label> [rate] [seed]
# Restarts Jaeger first (empty store, as before sessions 2, 2b and 3; D-115),
# waits for its query API, then runs the collector. Output in
# out/baseline/<UTC timestamp>-<label>/ and out/baseline/<label>.log.
set -euo pipefail
label="$1"; rate="${2:-30}"; seed="${3:-100}"
repo="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$repo"
exec 9>"$HOME/blastradius.lock"
flock -w 1800 9
{
  echo "$(date -u +%FT%TZ) session $label rate $rate seed $seed: restarting jaeger"
  docker compose -f deploy/compose.yaml restart jaeger
  for _ in $(seq 1 60); do
    [ "$(curl -s -o /dev/null -w '%{http_code}' http://127.0.0.1:16686/api/v3/services)" = 200 ] && break
    sleep 1
  done
  sleep 3
  .venv/bin/python -m blastradius.scripts.baseline --rate "$rate" --seed "$seed" --label "$label"
} >> "out/baseline/$label.log" 2>&1
