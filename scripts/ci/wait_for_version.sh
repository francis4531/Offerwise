#!/usr/bin/env bash
# Poll <base>/api/version until it reports <version> or <timeout> seconds pass.
# Render deploys take 3 to 12 minutes; the old service keeps answering with the
# previous version until the new one passes its health check, so "version
# matches" is the moment the deploy is actually live.
set -euo pipefail
BASE="${1:?base url}"; WANT="${2:?version}"; TIMEOUT="${3:-1800}"
deadline=$(( $(date +%s) + TIMEOUT ))
last=""
while [ "$(date +%s)" -lt "$deadline" ]; do
  got="$(curl -fsS --max-time 20 "$BASE/api/version" 2>/dev/null | python3 -c 'import sys,json
try: print(json.load(sys.stdin).get("version",""))
except Exception: print("")' || true)"
  if [ "$got" = "$WANT" ]; then
    echo "✓ $BASE serves v$WANT"; exit 0
  fi
  if [ "$got" != "$last" ]; then echo "  $BASE currently v${got:-unreachable}, waiting for v$WANT"; last="$got"; fi
  sleep 20
done
echo "::error::$BASE did not reach v$WANT within ${TIMEOUT}s (last seen: ${last:-unreachable})"
exit 1
