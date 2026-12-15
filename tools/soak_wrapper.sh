#!/usr/bin/env bash
# Waiting wrapper around a soak supervisor: records OS exit status and wall time.
# Usage: soak_wrapper.sh STATE_JSON -- command [args...]
set -u
STATE="${1:?usage: soak_wrapper.sh STATE_JSON -- command}"
shift
if [ "${1:-}" = "--" ]; then shift; fi
START=$(date +%s)
"$@"
CODE=$?
WALL=$(( $(date +%s) - START ))
FIN=$(date -u +%Y-%m-%dT%H:%M:%SZ)
python3 - "$STATE" "$CODE" "$WALL" "$FIN" <<'PY'
import json
import sys
state, code, wall, finished = sys.argv[1], int(sys.argv[2]), int(sys.argv[3]), sys.argv[4]
with open(state, "w") as handle:
    json.dump({"exit": code, "wall_time_s": wall, "finished_at": finished},
              handle, indent=2, sort_keys=True)
    handle.write("\n")
PY
exit "$CODE"
