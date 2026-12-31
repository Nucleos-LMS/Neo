#!/usr/bin/env bash
#
# postdeploy_smoke.sh <unit-name> — Layer 5 post-deploy gate.
#
# Wired into each prod unit as:
#   ExecStartPost=@NEO_HOME@/tools/postdeploy_smoke.sh %n
#
# Waits for the service to settle, then runs the subset of
# preflight_smoke.sh relevant to the unit that just (re)started. On
# failure it logs prominently to journal AND to an audit file, but it does
# NOT auto-rollback — rollback needs more thought re: in-flight state and
# is tracked as a separate ticket. Always exits 0 so a smoke failure can't
# wedge the service into a restart loop; the loud log is the signal.
#
#   POSTDEPLOY_SETTLE_SECS   seconds to wait before checking (default: 30)
#   POSTDEPLOY_AUDIT_LOG     failure audit log (default: $NEO_DATA/logs/postdeploy.log)
#
set -uo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
UNIT="${1:-unknown}"
SETTLE="${POSTDEPLOY_SETTLE_SECS:-30}"
# The data root: env, else this tree's .neo-layout, else <tree>/.neo-data.
_REPO="$(cd "$SCRIPT_DIR/.." && pwd)"
_DATA="${NEO_DATA:-}"
if [ -z "$_DATA" ] && [ -r "$_REPO/.neo-layout" ]; then
  _DATA="$(sed -n 's/^[[:space:]]*NEO_DATA[[:space:]]*=[[:space:]]*//p' "$_REPO/.neo-layout" | tail -n 1 | tr -d "\"'")"
fi
_DATA="${_DATA:-$_REPO/.neo-data}"
AUDIT_LOG="${POSTDEPLOY_AUDIT_LOG:-$_DATA/logs/postdeploy.log}"

# Map a unit name to the preflight steps that matter for it.
case "$UNIT" in
  neo-slack.service)              steps="acd" ;;    # creds, services, slack
  *triage*)                       steps="abce" ;;   # venv, creds, services, triage
  neo-voice.service)              steps="abcf" ;;   # venv, creds, services, voice
  neo-web.service)                steps="cg"  ;;    # services, web HTTP
  nginx*)                         steps="cg"  ;;
  *)                              steps="c"   ;;    # at minimum, is it active
esac

echo "postdeploy_smoke: unit=$UNIT settle=${SETTLE}s steps=$steps"

# Self-modification drift check. Neo edits its own code and
# nothing committed those edits, so they lived only on this box until the next
# checkout silently deleted them — prod was found 91 modified files deep on a
# 2-day-old commit. NON-FATAL on purpose: drift is not a reason to fail a
# deploy that already happened, but it must never again be invisible. Every
# service restart now prints it into the journal.
# --deployed: this script only ever runs on a box that SERVES traffic, so
# sitting on a non-deploy branch is drift here even though it is normal
# on a dev checkout.
if ! python3 "$SCRIPT_DIR/tree_drift.py" --quiet --deployed; then
  echo "postdeploy_smoke: WARNING — uncommitted changes to Neo's own code (see above); commit them on a branch and push or the next checkout will delete them" >&2
fi

# SDK/CLI version parity. The Claude that runs every web, email
# and Slack turn is the CLI bundled INSIDE claude-agent-sdk in the app venv
# — not /usr/bin/claude. Prod once ran a months-old bundled CLI while
# `claude --version` on the box looked current, so every restart now prints
# what the sessions ACTUALLY run into the journal. WARN-ONLY like the drift
# check above: the loud line is the signal, never a failed deploy.
python3 "$SCRIPT_DIR/claude_parity.py" || \
  echo "postdeploy_smoke: WARNING — claude_parity.py could not run" >&2

sleep "$SETTLE"

# A promotion engine that restarts its own host unit dies with it, stranding
# the finish (unrestarted units, unpushed origin, an open approval row, a
# dead-pid lock). This process belongs to the NEW instance, so
# it survives; the engine leaves a plan file naming what remains and this
# completes it. No-op whenever nothing is stranded.
python3 "$SCRIPT_DIR/neo_promote.py" --finish-pending || \
  echo "postdeploy_smoke: WARNING — a stranded promotion finish could not be recovered (see audit log)" >&2

# A missing check script is NOT a failed check: say "could not run" so nobody
# chases a service fault that was never measured (the script was
# left out of the install package and every restart logged "FAILED").
if [ ! -f "$SCRIPT_DIR/preflight_smoke.sh" ]; then
  msg="$(date -u +%FT%TZ) POSTDEPLOY CHECK COULD NOT RUN for $UNIT: $SCRIPT_DIR/preflight_smoke.sh is missing from this install (the service was NOT checked, pass or fail)"
  echo "!!! $msg" >&2
  mkdir -p "$(dirname "$AUDIT_LOG")" 2>/dev/null || true
  { echo "$msg"; } >>"$AUDIT_LOG" 2>/dev/null || true
  exit 0
fi

# Same for one check inside it whose tool is missing (the voice venv has no
# pytest): the others count, and that one is reported as not run, never as OK.
not_run_file="$(mktemp 2>/dev/null || true)"
PREFLIGHT_NOT_RUN_FILE="$not_run_file" PREFLIGHT_STEPS="$steps" "$SCRIPT_DIR/preflight_smoke.sh"
rc=$?
not_run=""
if [ -n "$not_run_file" ]; then
  not_run="$(paste -sd ';' "$not_run_file" 2>/dev/null)"
  rm -f "$not_run_file"
fi
if [ "$rc" -eq 0 ]; then
  if [ -n "$not_run" ]; then
    msg="$(date -u +%FT%TZ) POSTDEPLOY CHECK COULD NOT RUN for $UNIT: $not_run (the other checks passed)"
    echo "!!! $msg" >&2
    mkdir -p "$(dirname "$AUDIT_LOG")" 2>/dev/null || true
    { echo "$msg"; } >>"$AUDIT_LOG" 2>/dev/null || true
  else
    echo "postdeploy_smoke: $UNIT OK"
  fi
  exit 0
fi

msg="$(date -u +%FT%TZ) POSTDEPLOY SMOKE FAILED for $UNIT (steps=$steps) — investigate immediately, NO auto-rollback performed"
echo "!!! $msg" >&2
mkdir -p "$(dirname "$AUDIT_LOG")" 2>/dev/null || true
{ echo "$msg"; } >>"$AUDIT_LOG" 2>/dev/null || true
# Do not fail the unit — the loud log + audit line is the alert.
exit 0
