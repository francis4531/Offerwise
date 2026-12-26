#!/usr/bin/env bash
# OfferWise release: one command from a working tree to production.
#
#   scripts/ow_release.sh            # release the version in VERSION
#   scripts/ow_release.sh --dry-run  # run every check, push nothing
#
# What it does, in order:
#   1. Refuses a tree that is not on the `main` branch of
#      francis4531/Offerwise (the Release workflow watches that branch).
#   2. Refuses if VERSION is not above origin/main, if static/sw.js is not
#      stamped with it, or if CHANGELOG.md has no entry for it.
#   3. Runs the static guards (same set the workflow runs) so a push that
#      would fail the gate never leaves the machine.
#   4. Commits whatever is staged plus tracked modifications as
#      "v<VERSION>: <first changelog line>" and pushes to origin/main.
#   5. From there .github/workflows/release.yml takes over: gate, fast-forward
#      of the `production` branch, Render deploy, production smoke. Watch it at
#      https://github.com/francis4531/Offerwise/actions
#
# This replaces the tarball flow (ow_ship.sh / ow_ship_prod.sh), which still
# works but is no longer needed when the working tree is a clone of the repo.
set -euo pipefail

DRY=0; [ "${1:-}" = "--dry-run" ] && DRY=1
cd "$(git rev-parse --show-toplevel 2>/dev/null || { echo "✗ not inside a git clone"; exit 1; })"

say() { printf '%s\n' "$*"; }
die() { say "✗ $*"; exit 1; }

[ -f VERSION ] || die "no VERSION file here"
VER="$(tr -d '[:space:]' < VERSION)"
BRANCH="$(git rev-parse --abbrev-ref HEAD)"
REMOTE="$(git remote get-url origin 2>/dev/null || echo '')"
case "$REMOTE" in *francis4531/Offerwise*) ;; *) die "origin is '$REMOTE', expected francis4531/Offerwise";; esac
[ "$BRANCH" = "main" ] || die "on branch '$BRANCH'; releases go through 'main' (git checkout -B main origin/main)"

say "→ v$VER on $BRANCH"
git fetch origin --prune --quiet
MAIN_VER="$(git show origin/main:VERSION 2>/dev/null | tr -d '[:space:]' || echo 0.0.0)"
[ "$(printf '%s\n%s\n' "$MAIN_VER" "$VER" | sort -V | tail -1)" = "$VER" ] || die "VERSION $VER is not above main's $MAIN_VER"
[ "$VER" != "$MAIN_VER" ] || die "v$VER is already on main; bump VERSION"
grep -q "offerwise-v$VER" static/sw.js || die "static/sw.js CACHE_NAME is not 'offerwise-v$VER' (run scripts/stamp_assets.py)"
grep -q "^## v$VER" CHANGELOG.md || die "CHANGELOG.md has no '## v$VER' entry"
if git rev-parse --verify -q origin/staging >/dev/null && ! git merge-base --is-ancestor origin/staging HEAD; then
  die "origin/staging has commits you do not have; git pull --rebase origin staging first"
fi
if ! git merge-base --is-ancestor origin/main HEAD; then
  die "origin/main has commits that are not on this branch; git rebase origin/main first (promotion is fast-forward only)"
fi

say "→ guards"
node scripts/check_jsx.js static/app.html
node scripts/check_dup_declarations.js
node scripts/check_frontend.js
python3 scripts/check_html_js.py
python3 scripts/prepackage_guard.py

# never commit local databases, caches or secrets
for f in test_coverage.db test.db offerwise.db instance/offerwise.db .env; do
  git ls-files --error-unmatch "$f" >/dev/null 2>&1 && die "$f is tracked; remove it from git before releasing"
done

TITLE="$(sed -n "s/^## v$VER - \{0,1\}//p" CHANGELOG.md | head -1)"
MSG="v$VER${TITLE:+: $TITLE}"
if [ "$DRY" = 1 ]; then
  say "✓ dry run: would commit as '$MSG' and push to origin/main"
  git status --short | head -20
  exit 0
fi

git add -A
if git diff --cached --quiet; then
  say "  nothing new to commit; pushing current HEAD"
else
  git commit -q -m "$MSG"
  say "✓ committed: $MSG"
fi
git push origin HEAD:main
say ""
say "✓ pushed v$VER to main. The Release workflow runs the gate, moves the"
say "  production branch, and verifies the live site:"
say "  https://github.com/francis4531/Offerwise/actions/workflows/release.yml"
