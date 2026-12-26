#!/usr/bin/env bash
# Cheap post-deploy checks that need no credentials: health, version, the
# public pages return 200, the service worker and app shell are stamped with
# the deployed version, and no vendor name leaks into the app shell.
set -euo pipefail
BASE="${1:?base url}"
VER="$(curl -fsS --max-time 20 "$BASE/api/version" | python3 -c 'import sys,json;print(json.load(sys.stdin)["version"])')"
fail=0
check() { # path, expected substring (optional)
  local path="$1" want="${2:-}" body code
  body="$(curl -sS --max-time 30 -w '\n%{http_code}' "$BASE$path")" || { echo "✗ $path unreachable"; fail=1; return; }
  code="${body##*$'\n'}"; body="${body%$'\n'*}"
  if [ "$code" != "200" ]; then echo "✗ $path -> HTTP $code"; fail=1; return; fi
  if [ -n "$want" ] && ! grep -q -- "$want" <<<"$body"; then echo "✗ $path missing '$want'"; fail=1; return; fi
  echo "✓ $path"
}
check /api/health
check /api/version "\"$VER\""
check / 
check /static/app.html "standalone@7.29.7"
check /static/app.html "offerwise-v$VER\|v=$VER"
check /pricing
check /static/sw.js "offerwise-v$VER"
check "/static/js/compliance.js?v=$VER"
for vendor in rentcast walkscore hunter.io apollo.io snov.io airnow greatschools; do
  if curl -sS --max-time 30 "$BASE/static/app.html" | grep -qi "$vendor"; then echo "✗ vendor name '$vendor' visible in /app"; fail=1; fi
done
exit $fail
