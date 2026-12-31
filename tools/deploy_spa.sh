#!/bin/bash
# Build + deploy the Neo web app (web React SPA) to the live nginx
# root. This is THE canonical SPA deploy — it was undocumented tribal
# knowledge until recently (the homepage rebuild self-deployed
# through this exact rsync with no gate or paper trail).
#
#   bash tools/deploy_spa.sh
#
# Notes:
# - nginx serves /app/ from the web root: $NEO_WEB_ROOT, else $NEO_DATA/www
#   (neo.core.paths.web_root(); see the installed neo nginx site).
# - The service worker (sw.js) is served no-cache at /sw.js; an OPEN SPA tab
#   keeps running the old JS in memory until reload — tell users to reload.
# - Frontend-only changes need NO service restart.
set -euo pipefail

# The tree this script lives in is the one we build and publish.
NEO_HOME="${NEO_HOME:-$(cd "$(dirname "$0")/.." && pwd)}"
# shellcheck disable=SC1091
[ -f "$NEO_HOME/.neo-layout" ] && . "$NEO_HOME/.neo-layout"
NEO_DATA="${NEO_DATA:?set NEO_DATA (or write it to $NEO_HOME/.neo-layout)}"
REPO="$NEO_HOME"
APP_SRC=$REPO/web
DEST="${NEO_WEB_ROOT:-$NEO_DATA/www}"

cd "$APP_SRC"
echo "== gate: React rules-of-hooks (a hook below an early return crashed"
echo "   every task view on every platform, 2026-08-12 — tsc can't catch it)"
npx eslint src/ --rule '{"react-hooks/rules-of-hooks":"error"}' \
  --quiet 2>&1 | grep "rules-of-hooks" && {
    echo "DEPLOY BLOCKED: rules-of-hooks violation above"; exit 1; }
echo "== building web (tsc + vite)"
npm run build

# Keep a rollback copy of what's live BEFORE the destructive rsync — without
# it a bad deploy has nothing to restore (dist/ has already been rebuilt).
PREV="$DEST.prev"
if [ -d "$DEST" ]; then
  echo "== snapshotting current live app -> $PREV"
  rsync -a --delete "$DEST"/ "$PREV"/
fi

echo "== deploying dist/ -> $DEST"
rsync -a --delete dist/ "$DEST"/

# Stamp the deploy so /app/version.json tells us what's live.
VER=$(git -C "$REPO" rev-parse --short HEAD 2>/dev/null || echo unknown)
printf '{"commit": "%s", "deployed_at": "%s"}\n' "$VER" "$(date -u +%FT%TZ)" \
  > "$DEST/version.json"

echo "== live: ${NEO_PUBLIC_BASE_URL:-<public_base_url>}/app/ (commit $VER)"
echo "   open tabs run old JS until reloaded"

# ---------------------------------------------------------------------------
# Post-deploy smoke (tools/smoke) — drives the LIVE app in a real browser and
# fails on any pageerror / console.error / visible error boundary. This is the
# gate that would have caught the hooks-order crash (build was
# green; every task view was dead behind "Something glitched in this view").
#
#   SKIP_SMOKE=1   escape hatch — deploy without the browser gate
#   SMOKE_FULL=1   run the full device matrix (desktop + iPhone + iPad);
#                  default is desktop-chrome only to keep deploys fast
# ---------------------------------------------------------------------------
if [ "${SKIP_SMOKE:-0}" = "1" ]; then
  echo "== SKIP_SMOKE=1 — post-deploy smoke skipped (rollback copy: $PREV)"
else
  SMOKE_ARGS=(--devices desktop-chrome)
  [ "${SMOKE_FULL:-0}" = "1" ] && SMOKE_ARGS=()
  echo "== post-deploy smoke (${SMOKE_ARGS[*]:-full device matrix})"
  if ! bash "$REPO/tools/smoke/run.sh" "${SMOKE_ARGS[@]}"; then
    cat >&2 <<EOF

!!! POST-DEPLOY SMOKE FAILED — the app that is NOW LIVE is suspect.
!!! Screenshots + report: $REPO/tools/smoke/runs/<latest>/report.md
!!! ROLLBACK (restores the pre-deploy app):
!!!   rsync -a --delete $PREV/ $DEST/
!!! (then reload open tabs; sw.js is served no-cache so no SW purge needed)
EOF
    exit 1
  fi
  echo "== smoke green (rollback copy kept at $PREV)"
fi
