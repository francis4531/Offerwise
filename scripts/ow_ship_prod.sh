#!/usr/bin/env bash
# OfferWise — one-command deploy STRAIGHT TO PRODUCTION (v5.89.353).
#
# Same tarball handling as ~/ow_ship.sh (find newest build in ~/Downloads,
# verify, extract), then runs scripts/ow_deploy.sh with OW_BRANCH=main, which
# commits the build as "vX.Y.Z (production)" and pushes main. Render's
# production service builds from main. No staging stop, no promote step.
#
# Every guard in ow_deploy.sh still runs: GitHub identity, completeness
# (refuses a truncated extract), inline-JS / JSX / duplicate-declaration,
# prepackage import + coverage, and the version-regression guard (refuses a
# build whose VERSION is not newer than what main already has, so a tarball cut
# from an old base cannot roll production back).
#
# Use ~/ow_ship.sh when you want to look at staging first; use this one for
# hotfixes and small builds you are prepared to watch land. Save it once as
# ~/ow_ship_prod.sh:
#     cp ~/Downloads/offerwise_render/scripts/ow_ship_prod.sh ~/ow_ship_prod.sh && chmod +x ~/ow_ship_prod.sh
#
# Usage:
#   ~/ow_ship_prod.sh                   # newest offerwise_render_v*.tar.gz in ~/Downloads
#   ~/ow_ship_prod.sh 5.89.353          # a specific version
#   ~/ow_ship_prod.sh /path/build.tar.gz
#   OW_YES=1 ~/ow_ship_prod.sh 5.89.353 # skip the confirmation prompt
set -euo pipefail

DOWNLOADS="${OW_DOWNLOADS:-$HOME/Downloads}"
EXTRACT_TO="$DOWNLOADS/offerwise_render"

say() { printf '%s\n' "$*"; }
hr()  { printf '%s\n' "────────────────────────────────────────────────────────────"; }

# 1) Locate the tarball -------------------------------------------------------
arg="${1:-}"
if   [ -n "$arg" ] && [ -f "$arg" ]; then TARBALL="$arg"
elif [ -n "$arg" ]; then                  TARBALL="$DOWNLOADS/offerwise_render_v${arg#v}.tar.gz"
else TARBALL="$(ls -1 "$DOWNLOADS"/offerwise_render_v*.tar.gz 2>/dev/null | sort -t_ -k3 -V | tail -1)"
fi
[ -n "${TARBALL:-}" ] && [ -f "$TARBALL" ] || {
  say "✗ No build found in $DOWNLOADS (offerwise_render_v*.tar.gz)."
  say "  Pass a version or path, e.g.  ~/ow_ship_prod.sh 5.89.353"
  exit 1; }

say "→ Build: $(basename "$TARBALL")"
if command -v md5 >/dev/null 2>&1; then say "  md5:   $(md5 -q "$TARBALL")"
else say "  md5:   $(md5sum "$TARBALL" | awk '{print $1}')"; fi

# 2) Verify + extract ---------------------------------------------------------
gzip -t "$TARBALL" || { say "✗ Tarball is corrupt (incomplete download). Re-download and retry."; exit 1; }
rm -rf "$EXTRACT_TO"
tar xzf "$TARBALL" -C "$DOWNLOADS"
[ -f "$EXTRACT_TO/VERSION" ] && [ -f "$EXTRACT_TO/scripts/ow_deploy.sh" ] || {
  say "✗ Extract looks wrong (no VERSION / deploy script). Re-download and retry."; exit 1; }
grep -q 'standalone@7.29.7' "$EXTRACT_TO/static/app.html" || {
  say "✗ Safety check: Babel not pinned in app.html — not deploying."; exit 1; }
VER="$(cat "$EXTRACT_TO/VERSION")"
say "✓ Extracted v$VER (archive + Babel pin verified)"

if [ -f "$EXTRACT_TO/scripts/ow_ship_prod.sh" ] && [ -f "$0" ] && ! cmp -s "$EXTRACT_TO/scripts/ow_ship_prod.sh" "$0"; then
  say "ℹ A newer ow_ship_prod.sh ships in this build. To update your launcher:"
  say "    cp \"$EXTRACT_TO/scripts/ow_ship_prod.sh\" \"$0\""
fi

# 3) Confirm ------------------------------------------------------------------
say ""; hr; say "  v$VER → PRODUCTION (main), no staging stop"; hr
if [ "${OW_YES:-0}" != "1" ]; then
  printf "Deploy v%s straight to PRODUCTION? [y/N] " "$VER"
  reply=""; read -r reply </dev/tty || true
  case "$reply" in y|Y|yes|YES) ;; *) say "• Cancelled. Production unchanged."; exit 0;; esac
fi

# 4) Deploy to main -----------------------------------------------------------
if ! OW_BRANCH=main bash "$EXTRACT_TO/scripts/ow_deploy.sh"; then
  say "✗ Production deploy failed (see above). Nothing was pushed."
  exit 1
fi
say ""
say "✓ v$VER pushed to main. Render is building it now:"
say "    https://dashboard.render.com  →  offerwise  →  Events"
say "  Boot log should show 'app.py module-level setup complete'."
