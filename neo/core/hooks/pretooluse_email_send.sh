#!/usr/bin/env bash
# Pre-tool-use hook — gate email-send tools behind a Slack approval prompt.
#
# Wired into claude_code via PreToolUse matcher. See
# neo/core/hooks/settings.example.json for the registration block.
#
# A model can ignore the prompt-level "NEVER auto-send" rule, so unapproved
# sends must be blocked here. This hook is the tool-level safety
# net: any send_draft/send_message/gmail_send tool call is paused while
# the user is asked in Slack. Only their press on Approve proceeds; a no, an unclear
# answer or a timeout blocks.

set -euo pipefail

# Claude Code stops the tool only on exit code 2: any other failure would let
# the send through. So whatever goes wrong here ends in 2, with the reason.
stop() { trap '' PIPE; printf '%s\n' "email send blocked: $1" >&2 || true; exit 2; }
trap 'case $? in 0|2) ;; *) stop "the approval guard could not start" ;; esac' EXIT

HOOK_DIR="$(dirname "${BASH_SOURCE[0]}")"
HOOK_DIR="$(cd "$HOOK_DIR" && pwd)"
# The code checkout is three levels up (neo/core/hooks). Not taken
# from the environment: a setting must not choose the Python that runs the guard.
CODE_DIR="$(cd "$HOOK_DIR/../../.." && pwd)"

# Prefer the install venv (where slack_bolt + deps live); fall back to
# system python — the hook itself only needs stdlib so plain python3 works.
if [ -x "$CODE_DIR/.venv/bin/python" ]; then
    PYTHON="$CODE_DIR/.venv/bin/python"
else
    PYTHON="$(command -v python3)" || stop "the approval guard found no Python"
fi

# run_guard.py loads the instance env file (SLACK_BOT_TOKEN, NEO_DM_CHANNEL)
# the way systemd does for Neo's services, then becomes the guard.
rc=0 child=""
trap '[ -z "$child" ] || kill "$child" 2>/dev/null || true; stop "the approval guard was interrupted"' TERM HUP INT
"$PYTHON" "$HOOK_DIR/run_guard.py" pretooluse_email_send.py <&0 &
child=$!
wait "$child" || rc=$?
case "$rc" in 0|2) exit "$rc" ;; esac
stop "the approval guard failed (code $rc)"
