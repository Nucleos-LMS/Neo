#!/usr/bin/env bash
#
# preflight_smoke.sh — Layer 5 deploy gate (test-framework-phase1).
#
# Runs a fail-fast sequence of smoke checks that would have caught all
# three production failures from one week:
#
#   a. venv sanity        — every SDK venv can import claude_agent_sdk
#                           (caught: SDK installed in the app venv but not
#                           the voice venv → "No module named claude_agent_sdk")
#   b. credential ACL      — the service user can read each credential file
#                           (caught: chmod 600 on oauth_tokens.json stripped
#                           the service user's read access → triage MCP fallback broke)
#   c. service health      — prod units + nginx are active
#   d. Slack DM round-trip — synthetic event → non-empty reply + >=1 tool call
#   e. triage dry-run      — triage.py --dry-run output is anti-pattern free
#                           (caught: mcp_servers=[] → "MCP starvation")
#   f. voice synthetic     — the phone agent's call-path tests, on its own venv
#                           (no pytest or no tests there = "could not run")
#   g. web HTTP            — <public_base_url>/ → 200 + 5 security headers
#   h. journeys (J1-J6)    — tools/journeys/run_all.py --require-all-green
#                           (caught: a false-"fixed" — J2 fails when
#                           production-context spawn returns mcp_servers=[])
#
# Budget: ~5 min. First failing check exits non-zero and prints why.
#
# Everything is env-overridable so the gate can be pointed at a worktree
# and individual steps stubbed in tests (neo/tests/test_preflight_smoke.py).
#
#   PREFLIGHT_REPO          repo root (default: parent of this script's dir)
#   PREFLIGHT_STEPS         which steps to run, e.g. "abe" (default: abcdefg)
#   PREFLIGHT_SDK_VENVS     dirs (relative to the repo) whose .venv must import
#                           claude_agent_sdk (default: ". neo/channels/voice" —
#                           the app venv and the voice venv)
#   PREFLIGHT_CRED_DIR      credential dir (default: $NEO_CREDS_DIR, else $NEO_DATA/credentials)
#   PREFLIGHT_SERVICE_USER user that must be able to read creds (default: $NEO_USER,
#                           else the layout's NEO_USER, else neo)
#   PREFLIGHT_SERVICES      systemd units to check (default below)
#   PREFLIGHT_ECHO_URL      web URL (default: the org's public_base_url + "/";
#                           step g is skipped when neither is set)
#   PREFLIGHT_SYSTEMCTL     systemctl binary (default: systemctl)
#   PREFLIGHT_CURL          curl binary (default: curl)
#   PREFLIGHT_SCAN_PY       python that runs the anti-pattern scanner (default: python3)
#   PREFLIGHT_TRIAGE_CMD    command whose stdout is the triage output to scan
#   PREFLIGHT_SLACK_CMD     command for the Slack round-trip step (skipped if unset)
#   PREFLIGHT_VOICE_CMD     command for the voice synthetic step (default: the
#                           voice tests on the voice venv)
#   PREFLIGHT_NOT_RUN_FILE  when set, each check that could not run is appended
#                           here, one line each (postdeploy_smoke.sh reads it)
#
set -uo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO="${PREFLIGHT_REPO:-$(cd "$SCRIPT_DIR/.." && pwd)}"

STEPS="${PREFLIGHT_STEPS:-abcdefghi}"
SDK_VENVS="${PREFLIGHT_SDK_VENVS:-. neo/channels/voice}"
CRED_DIR="${PREFLIGHT_CRED_DIR:-${NEO_CREDS_DIR:-$(cd "$(dirname "$0")/.." && python3 -c "from neo.core.paths import creds_dir; print(creds_dir())")}}"
_LAYOUT_USER=""
if [ -r "$REPO/.neo-layout" ]; then
  _LAYOUT_USER="$(sed -n 's/^[[:space:]]*NEO_USER[[:space:]]*=[[:space:]]*//p' "$REPO/.neo-layout" | tail -n 1 | tr -d "\"'")"
fi
SVC_USER="${PREFLIGHT_SERVICE_USER:-${NEO_USER:-${_LAYOUT_USER:-neo}}}"
# Unit names by role (neo/core/units.py).
_UNITS_PY="$(dirname "${BASH_SOURCE[0]}")/../neo/core/units.py"
_DEF_SERVICES="$(python3 "$_UNITS_PY" slack voice web 2>/dev/null | sed 's/\([^ ]*\)/\1.service/g')"
SERVICES="${PREFLIGHT_SERVICES:-${_DEF_SERVICES:-neo-slack.service neo-voice.service neo-web.service} nginx}"
# The web host this instance serves its app on: the org's public_base_url
# (neo/core/public_urls). After the Neo host move
# the old host 301s page loads to the new one, so probing it failed this step on
# every neo-web restart. No hostname is baked in: unconfigured = step skipped.
_PUBLIC_URL="$(cd "$REPO" 2>/dev/null && timeout 15 python3 -c 'from neo.core import public_urls as p; print(p.url("/") if p.base_url() else "")' 2>/dev/null)"
ECHO_URL="${PREFLIGHT_ECHO_URL:-${_PUBLIC_URL}}"
SYSTEMCTL="${PREFLIGHT_SYSTEMCTL:-systemctl}"
CURL="${PREFLIGHT_CURL:-curl}"
SCAN_PY="${PREFLIGHT_SCAN_PY:-python3}"
MONITOR="${PREFLIGHT_MONITOR:-$REPO/tools/anti_pattern_monitor.py}"
APP_PY="${NEO_PYTHON:-$REPO/.venv/bin/python}"
VOICE_PY="${NEO_VOICE_PYTHON:-$REPO/neo/channels/voice/.venv/bin/python}"
TRIAGE_CMD="${PREFLIGHT_TRIAGE_CMD:-cd $REPO && $APP_PY -m neo.domain.triage --dry-run}"
JOURNEYS_CMD="${PREFLIGHT_JOURNEYS_CMD:-$SCAN_PY $REPO/tools/journeys/run_all.py --require-all-green}"

fail() { echo "PREFLIGHT FAIL: $*" >&2; exit 1; }
ok()   { echo "PREFLIGHT OK: $*"; }
# A check whose TOOL is missing measured nothing: neither a pass nor a failure.
NOT_RUN=""
could_not_run() {
  echo "PREFLIGHT COULD NOT RUN: $*" >&2
  NOT_RUN="${NOT_RUN:+$NOT_RUN; }$*"
  [[ -z "${PREFLIGHT_NOT_RUN_FILE:-}" ]] || echo "$*" >>"$PREFLIGHT_NOT_RUN_FILE"
}
want() { [[ "$STEPS" == *"$1"* ]]; }

# ---- a. venv sanity --------------------------------------------------------
step_venvs() {
  for dir in $SDK_VENVS; do
    py="$REPO/$dir/.venv/bin/python"
    name="$dir"; [[ "$dir" == "." ]] && name="app"
    if [[ ! -x "$py" ]]; then
      # No venv here — can't assert deps on a venv that isn't present.
      echo "  [venv] $name: no .venv at $py, skipping"
      continue
    fi
    if ! "$py" -c "import claude_agent_sdk" >/dev/null 2>&1; then
      fail "$name venv missing claude_agent_sdk"
    fi
    echo "  [venv] $name: claude_agent_sdk importable"
  done
  ok "venv sanity"
}

# ---- b. credential ACL -----------------------------------------------------
cred_readable() {
  local f="$1"
  if [[ "$(id -u)" == "0" ]]; then
    setsid -w runuser -u "$SVC_USER" -- test -r "$f" </dev/null >/dev/null 2>&1   # never root's terminal
  else
    test -r "$f"
  fi
}

step_creds() {
  if [[ ! -d "$CRED_DIR" ]]; then
    echo "  [creds] $CRED_DIR absent, skipping"
    ok "credential ACL (no cred dir)"
    return
  fi
  shopt -s nullglob
  local found=0
  for f in "$CRED_DIR"/*.json; do
    found=1
    if ! cred_readable "$f"; then
      fail "$SVC_USER user cannot read $(basename "$f")"
    fi
    echo "  [creds] $(basename "$f"): readable by $SVC_USER"
  done
  shopt -u nullglob
  [[ "$found" == "1" ]] || echo "  [creds] no *.json in $CRED_DIR"
  ok "credential ACL"
}

# ---- c. service health -----------------------------------------------------
step_services() {
  for svc in $SERVICES; do
    if ! "$SYSTEMCTL" is-active --quiet "$svc"; then
      fail "service $svc is not active"
    fi
    echo "  [svc] $svc: active"
  done
  ok "service health"
}

# ---- d. Slack DM round-trip ------------------------------------------------
step_slack() {
  if [[ -z "${PREFLIGHT_SLACK_CMD:-}" ]]; then
    echo "  [slack] PREFLIGHT_SLACK_CMD unset, skipping round-trip"
    ok "slack round-trip (skipped)"
    return
  fi
  if ! eval "$PREFLIGHT_SLACK_CMD"; then
    fail "slack DM round-trip failed (no reply or zero tool calls)"
  fi
  ok "slack round-trip"
}

# ---- e. triage dry-run -----------------------------------------------------
step_triage() {
  local out pat scan_rc
  out="$(eval "$TRIAGE_CMD" 2>&1)"
  pat="$(printf '%s\n' "$out" | "$SCAN_PY" "$MONITOR" --scan-stdin)"
  scan_rc=$?
  if [[ $scan_rc -eq 1 ]]; then
    fail "anti-pattern '$pat' detected in triage output"
  elif [[ $scan_rc -ne 0 ]]; then
    fail "triage anti-pattern scan failed (scanner rc=$scan_rc, monitor=$MONITOR)"
  fi
  ok "triage dry-run"
}

# ---- f. voice synthetic ----------------------------------------------------
step_voice() {
  if [[ -z "${PREFLIGHT_VOICE_CMD:-}" ]]; then
    local voice_dir="$REPO/neo/channels/voice" test_file="tests/test_pstn_unified.py" rc
    if [[ -x "$VOICE_PY" ]]; then
      # 42 = the interpreter works and has no pytest (the voice venv carries
      # only what the service needs). Any other non-zero is a broken venv,
      # which IS a voice failure.
      "$VOICE_PY" -c 'import importlib.util as u, sys; sys.exit(0 if u.find_spec("pytest") else 42)'
      rc=$?
      if [[ $rc -eq 42 ]]; then
        could_not_run "voice synthetic: pytest is not installed in the voice venv"
        return
      elif [[ $rc -ne 0 ]]; then
        fail "voice venv python does not run (rc=$rc, $VOICE_PY)"
      fi
      if [[ ! -f "$voice_dir/$test_file" ]]; then
        could_not_run "voice synthetic: $test_file is not in this install"
        return
      fi
      PREFLIGHT_VOICE_CMD="cd $voice_dir && $VOICE_PY -m pytest $test_file -q"
    else
      echo "  [voice] no voice venv, skipping synthetic pipeline check"
      ok "voice synthetic (skipped)"
      return
    fi
  fi
  if ! eval "$PREFLIGHT_VOICE_CMD"; then
    fail "voice synthetic check failed"
  fi
  ok "voice synthetic"
}

# ---- g. echo HTTP ----------------------------------------------------------
step_echo() {
  local headers status
  if [[ -z "$ECHO_URL" ]]; then
    echo "  [echo HTTP] no public_base_url configured (and no PREFLIGHT_ECHO_URL), skipping"
    return 0
  fi
  headers="$("$CURL" -sS -D - -o /dev/null --max-time 20 "$ECHO_URL" 2>/dev/null)"
  if [[ -z "$headers" ]]; then
    fail "echo HTTP unreachable at $ECHO_URL"
  fi
  status="$(printf '%s' "$headers" | head -1)"
  if ! printf '%s' "$status" | grep -qE '\s200(\s|$)'; then
    fail "echo HTTP did not return 200 ($status)"
  fi
  for h in Strict-Transport-Security X-Frame-Options X-Content-Type-Options \
           Referrer-Policy Content-Security-Policy; do
    if ! printf '%s' "$headers" | grep -qiE "^$h:"; then
      fail "echo HTTP missing security header: $h"
    fi
  done
  ok "echo HTTP (200 + 5 security headers)"
}

# ---- h. journeys (Layer 3) -------------------------------------------------
step_journeys() {
  # The install package ships no journeys or tests (neo/release/EXCLUDE*). Say
  # so, rather than fail a step that cannot exist there.
  if [[ -z "${PREFLIGHT_JOURNEYS_CMD:-}" && ! -f "$REPO/tools/journeys/run_all.py" ]]; then
    echo "  [journeys] tools/journeys/run_all.py not in this install, skipping"
    ok "journeys (not shipped, skipped)"
    return
  fi
  if ! eval "$JOURNEYS_CMD"; then
    fail "journey orchestrator (J1-J6) reported a failure"
  fi
  ok "journeys (J1-J6 green)"
}

# ---- i. member-task guard verdicts ------------------------------------------
# The super-admin workspace guard runs on every NON-super-admin task. A too-
# greedy rule silently degrades Neo for members/shared threads while every
# primary-user check stays green (guard blocked Neo's own
# calendar/Gmail heredocs on member tasks — no journey caught it because
# journeys all run as the primary user). This step executes the REAL emitted
# hook over the allowed/blocked verdict tables.
step_guard() {
  if [[ ! -f "$REPO/neo/tests/test_workspace_guard.py" ]]; then
    echo "  [guard] neo/tests/test_workspace_guard.py not in this install, skipping"
    ok "member-task guard verdicts (tests not shipped, skipped)"
    return
  fi
  if ! env -i PATH=/usr/bin:/bin HOME="$HOME" PYTEST_CURRENT_TEST=guard \
      python3 -m pytest "$REPO/neo/tests/test_workspace_guard.py" -q; then
    fail "workspace-guard verdicts failed — member tasks would degrade"
  fi
  ok "member-task guard verdicts (allowed/blocked tables green)"
}

main() {
  echo "preflight_smoke: repo=$REPO steps=$STEPS"
  want a && { echo "== a. venv sanity =="; step_venvs; }
  want b && { echo "== b. credential ACL =="; step_creds; }
  want c && { echo "== c. service health =="; step_services; }
  want d && { echo "== d. slack round-trip =="; step_slack; }
  want e && { echo "== e. triage dry-run =="; step_triage; }
  want f && { echo "== f. voice synthetic =="; step_voice; }
  want g && { echo "== g. echo HTTP =="; step_echo; }
  want h && { echo "== h. journeys (J1-J6) =="; step_journeys; }
  want i && { echo "== i. member-task guard verdicts =="; step_guard; }
  echo "PREFLIGHT PASSED${NOT_RUN:+ (could not run: $NOT_RUN)}"
}

main "$@"
