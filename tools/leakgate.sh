#!/bin/bash
# Leak gate for client-app publish/install paths (desktop app, Mac bridge).
#
#   bash tools/leakgate.sh [--require-roster] <dir> [--exclude GLOB]...
#
# Runs tools/neo_leakcheck.py over exactly what is about to ship and REFUSES
# (exit 1) on any blocking hit: an org's domain, mailbox, phone number,
# credential path, token or rostered name in a file that leaves this machine.
# Exit 0 = clean. Exit 2 = the gate itself could not run (no python3, no
# roster when --require-roster, unreadable allowlist/roster).
#
# The roster (the publisher's own names) comes from $NEO_LEAK_ROSTER, else the
# git-ignored neo/release/leak_roster.txt next to this checkout. Without one
# the scan still runs the generic shapes; --require-roster makes that a
# refusal (publishing from the server), NEO_LEAK_ALLOW_NO_ROSTER=1 is the
# explicit, logged exception.
#
# Callers: tools/publish_desktop.sh (before packaging), mac/setup.sh (before
# installing the LaunchAgent). Never bypass this by editing the caller; fix
# the hit (move the value to org data / the instance's own .env) or add a
# JUSTIFIED entry to neo/release/leak_allowlist.json.
set -uo pipefail

HERE="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
LEAKCHECK="$HERE/neo_leakcheck.py"

REQUIRE_ROSTER=0
if [ "${1:-}" = "--require-roster" ]; then REQUIRE_ROSTER=1; shift; fi
DIR="${1:-}"
if [ -z "$DIR" ]; then
  echo "usage: leakgate.sh [--require-roster] <dir> [--exclude GLOB]..." >&2
  exit 2
fi
shift
if [ ! -d "$DIR" ]; then
  echo "LEAK GATE: $DIR is not a directory" >&2
  exit 2
fi
if ! command -v python3 >/dev/null 2>&1 || [ ! -f "$LEAKCHECK" ]; then
  echo "LEAK GATE: cannot run (python3 or $LEAKCHECK missing) — refusing to ship unscanned." >&2
  exit 2
fi

ARGS=("$DIR" "$@")
if [ "$REQUIRE_ROSTER" = 1 ]; then
  if [ "${NEO_LEAK_ALLOW_NO_ROSTER:-}" = 1 ]; then
    echo "LEAK GATE: NEO_LEAK_ALLOW_NO_ROSTER=1 — names are NOT checked, generic shapes only" >&2
  else
    ARGS+=(--require-roster)
  fi
fi

OUT=$(python3 "$LEAKCHECK" "${ARGS[@]}" 2>&1)
RC=$?
case $RC in
  0)
    echo "LEAK GATE: clean — $DIR"
    printf '%s\n' "$OUT" | tail -n 2 >&2
    exit 0 ;;
  1)
    {
      echo "================================================================"
      echo "LEAK GATE REFUSED: $DIR carries org-specific data that would ship."
      echo "Blocking hits (file:line [pattern] match):"
      printf '%s\n' "$OUT" | sed 's/^/  /'
      echo
      echo "Fix: move the value into org data / this instance's own config, or"
      echo "use neutral wording (example.com, Alex Example, 555-01xx). A value"
      echo "that genuinely must ship needs a JUSTIFIED entry in"
      echo "neo/release/leak_allowlist.json. Nothing was published or installed."
      echo "================================================================"
    } >&2
    exit 1 ;;
  *)
    {
      echo "LEAK GATE: could not complete the scan (exit $RC) — refusing."
      printf '%s\n' "$OUT" | sed 's/^/  /'
      if [ "$REQUIRE_ROSTER" = 1 ]; then
        echo "Publishing needs the leak roster: export NEO_LEAK_ROSTER=<roster file> or"
        echo "install it at neo/release/leak_roster.txt (template: neo/release/leak_roster.example)."
        echo "Deliberate exception: NEO_LEAK_ALLOW_NO_ROSTER=1."
      fi
    } >&2
    exit 2 ;;
esac
