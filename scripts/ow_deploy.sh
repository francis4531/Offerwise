#!/usr/bin/env bash
# OfferWise — deploy a build to STAGING (history-preserving, no force-push).
#
# Replaces the old `git init && git push --force` flow, which wiped history on
# every deploy (so there was no rollback) and pushed straight to prod. This
# keeps one persistent clone with real history, commits normally, and pushes to
# the `staging` branch → Render's staging service deploys it. You verify on the
# staging URL, then run scripts/ow_promote.sh to ship the SAME commit to prod.
#
# Usage:
#   scripts/ow_deploy.sh [path-to-extracted-build]   # defaults to this build
# Env:
#   OW_REPO   persistent local working clone (default: ~/offerwise-deploy)
#   OW_GIT    git remote URL (default: the GitHub repo Render watches)
#   OW_GIT_USER  GitHub account that MUST own the push (default: francis4531)
#
# MULTI-ACCOUNT SAFETY (v5.89.304)
#   If you use more than one GitHub account on this machine (e.g. a work account
#   and this one), macOS Keychain will happily hand git the WRONG cached token and
#   the push dies with:
#       remote: Permission to francis4531/Offerwise.git denied to <other-account>
#   The fix is an SSH host alias per account, so the key — not a shared keychain
#   entry — decides the identity. Run scripts/ow_git_setup.sh once to configure it.
#   This script then VERIFIES the effective identity before pushing and refuses to
#   continue if it isn't OW_GIT_USER, so a wrong-account push can't reach the repo.
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
BUILD_DEFAULT="$(dirname "$SCRIPT_DIR")"
_build_arg="${1:-$BUILD_DEFAULT}"
# Resolve to an ABSOLUTE path before we cd into the clone — otherwise a relative
# arg (e.g. "offerwise_render") breaks once the working dir changes.
BUILD="$(cd "$_build_arg" 2>/dev/null && pwd || true)"
[ -n "$BUILD" ] || { echo "✗ build dir '$_build_arg' not found"; exit 1; }
OW_REPO="${OW_REPO:-$HOME/offerwise-deploy}"
# Default to the SSH alias set up by scripts/ow_git_setup.sh. Falls back to HTTPS
# only if you override OW_GIT explicitly.
OW_GIT="${OW_GIT:-git@github-offerwise:francis4531/Offerwise.git}"
OW_GIT_USER="${OW_GIT_USER:-francis4531}"
# v5.89.353: target branch. "staging" (default) feeds the staging service and
# scripts/ow_promote.sh fast-forwards main afterwards. "main" deploys straight
# to PRODUCTION; scripts/ow_ship_prod.sh is the wrapper that sets it.
OW_BRANCH="${OW_BRANCH:-main}"   # v5.89.358: staging retired; main is the release branch
case "$OW_BRANCH" in staging|main) ;; *) echo "✗ OW_BRANCH must be staging or main (got '$OW_BRANCH')"; exit 1;; esac
# Commit author for deploy commits. Always the OfferWise identity, never the
# machine's global git email (which is the work account on a multi-account box).
OW_GIT_EMAIL="${OW_GIT_EMAIL:-francis@getofferwise.ai}"
# How many downloaded build tarballs to keep alongside the build (0 = keep all).
OW_KEEP_TARBALLS="${OW_KEEP_TARBALLS:-5}"

# ── Stale-artifact cleanup (v5.89.308) ───────────────────────────────────────
# Double-clicking a .tar.gz in Finder extracts NEXT TO the existing folder as
# "offerwise_render 2", "offerwise_render 3", ... Those are complete but STALE
# builds, and the completeness guard can't catch a stale-but-complete tree — so
# invoking a script from the wrong one silently deploys the wrong version.
# Remove them automatically, and prune old tarballs so "which build is current"
# is never ambiguous.
_cleanup_stale_artifacts() {
  local parent; parent="$(dirname "$BUILD")"
  local removed=0

  # 1. Finder duplicate build folders: exactly "<buildname> <digits>".
  #    Guarded hard: must be a directory, must sit beside BUILD, must NOT be
  #    BUILD, and must contain a VERSION file (proving it is a build tree and
  #    not something of yours that happens to match).
  local base; base="$(basename "$BUILD")"
  local d
  for d in "$parent/$base "[0-9]*; do
    [ -d "$d" ] || continue
    [ "$d" != "$BUILD" ] || continue
    [ -f "$d/VERSION" ] || continue
    case "$(basename "$d")" in
      "$base "[0-9]|"$base "[0-9][0-9]) ;;   # only "<base> N" / "<base> NN"
      *) continue ;;
    esac
    echo "  removing stale duplicate build: $(basename "$d") (v$(cat "$d/VERSION" 2>/dev/null || echo '?'))"
    rm -rf "$d"
    removed=$((removed + 1))
  done

  # 2. Old tarballs — keep the newest OW_KEEP_TARBALLS.
  if [ "$OW_KEEP_TARBALLS" -gt 0 ] 2>/dev/null; then
    local old
    # shellcheck disable=SC2012  # ls -t is fine here; names are ours and have no newlines
    old="$(ls -t "$parent"/offerwise_render_v*.tar.gz 2>/dev/null | tail -n +"$((OW_KEEP_TARBALLS + 1))" || true)"
    if [ -n "$old" ]; then
      while IFS= read -r f; do
        [ -n "$f" ] || continue
        echo "  removing old tarball: $(basename "$f")"
        rm -f "$f"
        removed=$((removed + 1))
      done <<< "$old"
    fi
  fi

  [ "$removed" -gt 0 ] && echo "✓ Cleaned $removed stale artifact(s) in $parent"
  return 0
}
_cleanup_stale_artifacts

# ── Identity guard ────────────────────────────────────────────────────────────
# Confirm the credentials git will actually use belong to OW_GIT_USER, BEFORE we
# touch the network. Fails loudly with the exact remedy rather than letting the
# push 403 after all the build work is done.
_verify_git_identity() {
  case "$OW_GIT" in
    git@*)
      local host="${OW_GIT#git@}"; host="${host%%:*}"
      local who
      # `ssh -T git@host` exits non-zero by design; the greeting is on stderr.
      who="$(ssh -o BatchMode=yes -o StrictHostKeyChecking=accept-new -T "git@${host}" 2>&1 || true)"
      if printf '%s' "$who" | grep -q "Hi ${OW_GIT_USER}[!/]"; then
        echo "✓ GitHub identity: ${OW_GIT_USER} (via ssh alias '${host}')"
        return 0
      fi
      echo "✗ Wrong GitHub identity for this repo."
      echo "  Expected: ${OW_GIT_USER}"
      echo "  Got:      ${who:-<no response>}"
      echo ""
      echo "  Run once to fix:  scripts/ow_git_setup.sh"
      echo "  (sets up an SSH alias so this repo always uses ${OW_GIT_USER},"
      echo "   leaving your other GitHub account untouched.)"
      exit 1
      ;;
    https://*)
      echo "⚠ Remote is HTTPS — identity can't be verified before pushing, and on a"
      echo "  multi-account machine the Keychain may supply the wrong token."
      echo "  Recommended: run scripts/ow_git_setup.sh to switch this clone to SSH."
      ;;
  esac
}
_verify_git_identity

[ -f "$BUILD/VERSION" ] || { echo "✗ '$BUILD' has no VERSION file — not a build dir."; exit 1; }
VER="$(cat "$BUILD/VERSION")"

if [ ! -d "$OW_REPO/.git" ]; then
  echo "→ First run: cloning $OW_GIT into $OW_REPO (keeps history → enables rollback)"
  git clone "$OW_GIT" "$OW_REPO"
fi

cd "$OW_REPO"

# v5.89.304: if this clone predates the multi-account fix its remote is still the
# HTTPS URL, which is what lets the Keychain hand git the wrong account's token.
# Re-point it at the configured (SSH alias) URL so identity is decided by the key.
_current_remote="$(git remote get-url origin 2>/dev/null || echo '')"
if [ -n "$_current_remote" ] && [ "$_current_remote" != "$OW_GIT" ]; then
  echo "→ Re-pointing origin to the identity-safe remote:"
  echo "    was: $_current_remote"
  echo "    now: $OW_GIT"
  git remote set-url origin "$OW_GIT"
fi

# Pin the commit author for THIS clone only, so deploys are attributed to the
# OfferWise account even when the machine's global git identity is the other one.
# v5.89.306: pin the commit identity for THIS clone unconditionally. Previously the
# email was only set if OW_GIT_EMAIL happened to be exported, so deploys silently
# inherited the machine's global git email (the work account on a multi-account box).
# Deploy commits must always be attributed to the OfferWise identity.
git config user.email "$OW_GIT_EMAIL"
git config user.name "$OW_GIT_USER"

git fetch origin --prune

# Get onto the target branch (staging is created from main the first time).
if git ls-remote --exit-code --heads origin "$OW_BRANCH" >/dev/null 2>&1; then
  git checkout -B "$OW_BRANCH" "origin/$OW_BRANCH"
  # Staging must stay a descendant of main or ow_promote.sh (fast-forward only)
  # cannot promote. If main moved ahead (a direct-to-prod build, a cloud
  # session), restart staging from main before layering this build on top.
  if [ "$OW_BRANCH" = "staging" ] && git merge-base --is-ancestor origin/staging origin/main \
     && [ "$(git rev-parse origin/staging)" != "$(git rev-parse origin/main)" ]; then
    echo "→ main is ahead of staging; rebasing staging onto origin/main first."
    git checkout -B staging origin/main
  fi
elif [ "$OW_BRANCH" = "staging" ]; then
  echo "→ No staging branch yet — creating it from main."
  git checkout -B staging origin/main
else
  echo "✗ origin has no '$OW_BRANCH' branch"; exit 1
fi

# ── Version-regression guard (v5.89.353) ────────────────────────────────────
# A build is assembled from a tarball, not from the branch, so a tarball cut
# from an older base silently REVERTS whatever landed on the branch since
# (rsync --delete mirrors the build exactly). 2026-12-23: a v5.89.350 tarball
# built on .349 was about to overwrite main, which was already at .352 from a
# cloud session (DMARC checker, CI fix). Refuse unless the build's VERSION is
# strictly newer than the branch's, and show what would be lost.
_branch_ver="$(git show "origin/$OW_BRANCH:VERSION" 2>/dev/null || echo 0.0.0)"
if [ "$(printf '%s\n%s\n' "$_branch_ver" "$VER" | sort -V | tail -1)" != "$VER" ] || [ "$_branch_ver" = "$VER" ]; then
  echo "✗ ABORT — build is v$VER but origin/$OW_BRANCH is already at v$_branch_ver."
  echo "  Deploying would roll the branch back. Commits on $OW_BRANCH since the build's base:"
  git log --oneline -8 "origin/$OW_BRANCH" | sed 's/^/      /'
  echo "  Rebuild on top of origin/$OW_BRANCH with a higher VERSION, then retry."
  echo "  (Override only if you really mean to roll back:  OW_ALLOW_ROLLBACK=1)"
  [ "${OW_ALLOW_ROLLBACK:-0}" = "1" ] || exit 1
fi

# ── Completeness guard (v5.89.190) ──────────────────────────────────────────
# The rsync below uses --delete: it mirrors $BUILD exactly, so ANY file missing
# from the build tree is deleted from the deploy clone (and thus the live
# service). A truncated/partial tarball extract therefore becomes mass deletion
# of live modules — this is exactly the v5.89.186 incident, where a half-finished
# extract dropped analysis_routes.py / ml_inference.py and crash-looped staging.
# Refuse to proceed if the build tree looks incomplete, BEFORE any --delete runs.
_required=(VERSION app.py analysis_routes.py ml_inference.py model_config.py db_url.py static/app.html static/admin.html static/sw.js requirements.txt)
_missing=()
for _f in "${_required[@]}"; do
  [ -f "$BUILD/$_f" ] || _missing+=("$_f")
done
if [ "${#_missing[@]}" -gt 0 ]; then
  echo "✗ ABORT — build tree '$BUILD' is missing required files:"
  printf '      %s\n' "${_missing[@]}"
  echo "  Almost always a truncated/partial tarball extract. NOT deploying —"
  echo "  rsync --delete would mirror these gaps and delete the live modules."
  echo "  Re-download the tarball (verify md5), re-extract, and retry."
  exit 1
fi
_count="$(find "$BUILD" -type f -not -path '*/.git/*' -not -path '*/__pycache__/*' -not -name '*.pyc' | wc -l | tr -d ' ')"
_min_files=450
if [ "$_count" -lt "$_min_files" ]; then
  echo "✗ ABORT — build tree has only $_count files (floor is $_min_files)."
  echo "  A complete build is ~590 files; this looks like an incomplete extract."
  echo "  NOT deploying (rsync --delete unsafe). Re-extract and retry."
  exit 1
fi
echo "✓ Completeness guard passed — $_count files, all required modules present."

# Inline-JS guard: every <script> block in admin.html must parse. A dropped
# declaration or top-level await halts the whole block and white-screens the admin
# panel — and that only surfaces when the WHOLE block is parsed, not a function in
# isolation. Fails closed (set -e aborts the deploy) so a broken panel can't ship.
echo "→ Validating inline admin JS (node --check every block)…"
python3 "$BUILD/scripts/check_html_js.py" "$BUILD/static/admin.html"

# JSX guard: the buyer report's <script type="text/babel"> block must compile
# (app.html is the most edit-prone file; a JSX syntax error white-screens the
# report). Babel-compiles it exactly like the browser; fails closed.
echo "→ Validating buyer-report JSX (Babel compile)…"
# The app runs on in-browser Babel; the guard needs @babel locally (build-time
# only). Ensure it just-in-time so the guard is self-sufficient — no node_modules
# shipped in the tarball.
if ! ( cd "$BUILD" && node -e "require.resolve('@babel/preset-react')" ) >/dev/null 2>&1; then
  echo "  installing JSX-guard deps (@babel/core, @babel/preset-react)…"
  if [ -f "$BUILD/package-lock.json" ]; then
    ( cd "$BUILD" && npm ci --silent ) \
      || { echo "  ✗ npm ci failed — cannot validate JSX. Aborting deploy."; exit 1; }
  else
    ( cd "$BUILD" && npm install --no-save --silent "@babel/core@^7" "@babel/preset-react@^7" ) \
      || { echo "  ✗ could not install Babel — cannot validate JSX. Aborting deploy."; exit 1; }
  fi
fi
node "$BUILD/scripts/check_jsx.js" "$BUILD/static/app.html"

# Duplicate/self-referential lexical declaration guard (v5.89.295): catches the bug
# class that white-screened analysis in .293/.294 — a `const x = ... || x` /
# duplicate `const x` in the same scope. Valid JS syntax (check_jsx compiles it), so
# only this static-scope check catches it before it ships.
node "$BUILD/scripts/check_dup_declarations.js" \
  || { echo "  ✗ duplicate/self-referential declaration in app.html. Aborting deploy."; exit 1; }

# Import + coverage guard (v5.89.274): catches the two failure classes py_compile
# can't — a module-level NameError that dead-boots the worker, and an API-coverage
# regression. Exit 1 = real code bug (block); exit 2 = app deps not installed here
# (can't verify — warn, don't block, since CI will still check).
set +e
python3 "$BUILD/scripts/prepackage_guard.py"
_guard_rc=$?
set -e
if [ "$_guard_rc" = "1" ]; then
  echo "✗ prepackage guard failed — a code bug that would break boot or CI. Aborting."
  exit 1
elif [ "$_guard_rc" = "2" ]; then
  echo "⚠ prepackage guard could not verify imports (app deps not installed locally) — CI will still check."
fi

# Sync the new build over the working tree: --delete propagates removed files,
# --exclude keeps the real git history intact.
rsync -a --delete --exclude='.git/' "$BUILD"/ "$OW_REPO"/

git add -A
if git diff --cached --quiet; then
  echo "• No changes vs current $OW_BRANCH — nothing to deploy."
  exit 0
fi
if [ "$OW_BRANCH" = "main" ]; then
  git commit -m "v$VER (production)"
  git push origin main
  echo ""
  echo "╔══════════════════════════════════════════════════════════════╗"
  echo "║  DEPLOYMENT  v$VER"
  echo "║  ENVIRONMENT  ▶▶  PRODUCTION   (offerwise)"
  echo "║  URL          https://www.getofferwise.ai"
  echo "║  Render builds from main now; watch the dashboard for boot."
  echo "╚══════════════════════════════════════════════════════════════╝"
else
  git commit -m "v$VER (staging)"
  git push origin staging
  echo "✓ Pushed v$VER to staging → Render staging service will deploy."
  echo "  Verify on the staging URL, then:  scripts/ow_promote.sh"
  echo ""
  echo "╔══════════════════════════════════════════════════════════════╗"
  echo "║  DEPLOYMENT  v$VER"
  echo "║  ENVIRONMENT  ▶▶  STAGING   (offerwise-staging)"
  echo "║  URL          https://offerwise-staging.onrender.com"
  echo "║  NOT in production — promote with scripts/ow_promote.sh"
  echo "╚══════════════════════════════════════════════════════════════╝"
fi
