#!/usr/bin/env bash
# tools/neo_diag.sh — read-only production diagnostics (idea 8).
#
# Runs as the Neo service user. Gathers service health, journals, nginx tails
# and system state into one report, on stdout AND $HOME/diag-<utc>.txt
# (NEO_DIAG_OUT_DIR overrides the directory). It NEVER mutates anything:
# every command is a read, and the privileged ones go through `sudo -n`
# against the scoped grant in tools/sudoers/neo-diag. When the grant is not
# installed, each privileged section degrades to
#   (permission denied — needs the diag sudo grant)
# instead of aborting, so the unprivileged sections still report.
#
# Install the grant (one time, as root): render the @NEO_USER@ template in
# tools/sudoers/neo-diag into /etc/sudoers.d/neo-diag (mode 0440), then
# `visudo -c` — see the header of that file.
#
# Env overrides (all optional, mainly for tests; ECHO_DIAG_* still honoured):
#   NEO_DIAG_OUT_DIR     where diag-<utc>.txt lands (default $HOME)
#   NEO_DIAG_WORKSPACES  workspace root scanned for stale .session-streaming
#                        stamps (default WORKSPACE_BASE, else $NEO_DATA/workspaces)
#   NEO_DIAG_TMP_DIR     directory counted for neo-*/echo-* temp files (default /tmp)
#   NEO_DIAG_SUDO        privilege wrapper (default "sudo -n")
#   VULCAN_PORT          healthz port probed first (default 8443)

set -u

DENIED="(permission denied — needs the diag sudo grant)"
HERE_REPO="$(cd "$(dirname "$(readlink -f "$0")")/.." && pwd)"
# The install layout: env first, then this tree's .neo-layout, then the tree.
layout_get() {
    [ -r "$HERE_REPO/.neo-layout" ] || return 0
    sed -n "s/^[[:space:]]*$1[[:space:]]*=[[:space:]]*//p" "$HERE_REPO/.neo-layout" |
        tail -n 1 | tr -d "\"'"
}
NEO_HOME_DIR="${NEO_HOME:-$(layout_get NEO_HOME)}"; NEO_HOME_DIR="${NEO_HOME_DIR:-$HERE_REPO}"
NEO_DATA_DIR="${NEO_DATA:-$(layout_get NEO_DATA)}"; NEO_DATA_DIR="${NEO_DATA_DIR:-$NEO_HOME_DIR/.neo-data}"
OUT_DIR="${NEO_DIAG_OUT_DIR:-${ECHO_DIAG_OUT_DIR:-${HOME:-/tmp}}}"
WS_DIR="${NEO_DIAG_WORKSPACES:-${ECHO_DIAG_WORKSPACES:-${WORKSPACE_BASE:-$NEO_DATA_DIR/workspaces}}}"
TMP_DIR="${NEO_DIAG_TMP_DIR:-${ECHO_DIAG_TMP_DIR:-/tmp}}"
PORT="${VULCAN_PORT:-8443}"
SUDO=${NEO_DIAG_SUDO:-${ECHO_DIAG_SUDO:-"sudo -n"}}
UTC="$(date -u +%Y-%m-%dT%H%M%SZ)"
OUT="$OUT_DIR/diag-$UTC.txt"

# Privileged READ. The argument shapes used below mirror, exactly, the
# command specs in tools/sudoers/neo-diag — change one and you must change
# the other (test_neo_diag pins the parity with a recording stub).
priv() {
    local out rc
    out=$($SUDO "$@" 2>&1); rc=$?
    case "$out" in
        *"a password is required"*|*"not allowed to execute"*|*"command not found"*)
            echo "$DENIED"; return 0 ;;
    esac
    if [ -z "$out" ] && [ "$rc" -ne 0 ]; then
        echo "$DENIED"; return 0
    fi
    printf '%s\n' "$out"
}

sec() { printf '\n===== %s =====\n' "$1"; }

report() {
    echo "neo_diag $UTC on $(hostname) as $(id -un) — read-only"

    sec "healthz"
    local p body
    for p in "$PORT" 8765; do
        if body=$(curl -sS -m 5 "http://127.0.0.1:$p/healthz" 2>/dev/null) && [ -n "$body" ]; then
            echo "port $p: $body"
            break
        fi
        echo "port $p: (no answer)"
    done

    local units u
    # Our units are named by role (neo/core/units.py): neo-*.
    units=$(systemctl list-units --all --no-legend --plain 'neo-*' 2>/dev/null | awk '{print $1}')
    if [ -z "$units" ]; then
        units=$(ls /etc/systemd/system/neo-*.service 2>/dev/null | xargs -rn1 basename)
    fi

    sec "neo-* units (state / NRestarts / since)"
    local shown
    for u in $units; do
        echo "--- $u"
        shown=$(priv systemctl show "$u")
        if [ "$shown" = "$DENIED" ]; then
            echo "$DENIED"
        else
            printf '%s\n' "$shown" |
                /bin/grep -E '^(ActiveState|SubState|NRestarts|ExecMainStartTimestamp)=' || true
        fi
        priv systemctl status "$u" | sed -n '1,10p'
    done
    [ -n "$units" ] || echo "(no neo-* units found)"

    sec "journals — last 200 lines per neo-* unit"
    for u in $units; do
        echo "--- $u"
        priv journalctl -u "$u" -n 200 --no-pager
    done
    [ -n "$units" ] || echo "(no neo-* units found)"

    sec "nginx — error/access tails + journal"
    echo "--- /var/log/nginx/error.log"
    priv tail -n 100 /var/log/nginx/error.log
    echo "--- /var/log/nginx/access.log"
    priv tail -n 100 /var/log/nginx/access.log
    echo "--- journal"
    priv journalctl -u nginx -n 50 --no-pager

    sec "disk / memory / uptime"
    df -h 2>/dev/null
    echo
    free -m 2>/dev/null
    echo
    uptime 2>/dev/null

    sec "listening sockets"
    priv ss -ltnp

    sec "neo_worker scan (/proc, by contract — see tools/clear_stacked_workers.py)"
    local d cmd found=0
    for d in /proc/[0-9]*; do
        cmd=$(tr '\0' ' ' < "$d/cmdline" 2>/dev/null) || continue
        case "$cmd" in
            *neo.web.neo_worker*)
                echo "pid ${d#/proc/}: $cmd"
                found=$((found + 1)) ;;
        esac
    done
    echo "total: $found — two with the same trailing task number are stacked and clobber each other's output jsonl"

    sec ".session-streaming stamps older than 10 minutes"
    if [ -d "$WS_DIR" ]; then
        local stale
        stale=$(find "$WS_DIR" -maxdepth 2 -name .session-streaming -mmin +10 2>/dev/null)
        if [ -n "$stale" ]; then printf '%s\n' "$stale"; else echo "(none)"; fi
    else
        echo "(workspace dir $WS_DIR unreadable — $DENIED)"
    fi

    sec "temp files matching neo-*/echo-* under $TMP_DIR"
    echo "count: $(find "$TMP_DIR" -maxdepth 1 \( -name 'neo-*' -o -name 'echo-*' \) 2>/dev/null | wc -l)"
}

if ( : > "$OUT" ) 2>/dev/null; then
    report 2>&1 | tee "$OUT"
    echo >&2 "(written to $OUT)"
else
    echo >&2 "(cannot write $OUT — stdout only)"
    report 2>&1
fi
exit 0
