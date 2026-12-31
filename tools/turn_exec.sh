#!/usr/bin/env bash
# Launch Neo's Claude CLI as the requester's pool account (tenant boundary
# phase 3 — see neo/core/turn_user.py). The SDK spawns THIS as `cli_path`
# with the usual CLI argv; stage 1 (running as the service user) sudo's to the pool
# account named in NEO_TURN_RUN_AS (legacy ECHO_TURN_RUN_AS), re-entering itself with --inner; stage 2
# (running as that account) sets HOME inside the workspace and execs the real
# CLI. The whole env crosses sudo (the sudoers line carries SETENV; the env
# was already reduced to the allowlist by spawn_options.scrub_turn_env).
#
# sudoers (installed by tools/turn_users_provision.sh):
#   <service user> ALL=(%neo-turns) NOPASSWD:SETENV: <repo>/tools/turn_exec.sh
#
# Fails CLOSED: with no account named, no sudo scope, or no CLI, it exits
# non-zero and the SDK reports a failed connect — the turn never runs as the
# worker by accident.
set -u

# NEO_ names are canonical; the ECHO_ twins are read as a fallback so a worker
# still running pre-rename code keeps working (MIRROR, lane neoenv).
RUN_AS="${NEO_TURN_RUN_AS:-${ECHO_TURN_RUN_AS:-}}"

if [ "${1:-}" = "--inner" ]; then
    shift
    for ((i = 1; i <= ${NEO_TURN_ARGC:-0}; i++)); do
        _A="NEO_TURN_ARG_$i"; set -- "$@" "${!_A#=}"; unset "$_A"
    done
    unset NEO_TURN_ARGC
    TURN_CLI="${NEO_TURN_CLI:-${ECHO_TURN_CLI:-}}"
    TURN_HOME="${NEO_TURN_HOME:-${ECHO_TURN_HOME:-}}"
    : "${TURN_CLI:?NEO_TURN_CLI unset}"
    export HOME="${TURN_HOME:?NEO_TURN_HOME unset}"
    mkdir -p "$HOME" 2>/dev/null || true
    export XDG_CONFIG_HOME="$HOME/.config" XDG_CACHE_HOME="$HOME/.cache"
    # Temporary files are nobody else's to read. Every turn account is in one group,
    # so not even that. The workspace has its own access list, which this leaves alone.
    umask 077
    # In /tmp and not in the workspace: a socket path has to stay short.
    _T="/tmp/neo-$(id -un)"
    mkdir -m 700 "$_T" 2>/dev/null || true
    if [ -L "$_T" ] || [ ! -d "$_T" ] || [ ! -O "$_T" ]; then
        _T="$(mktemp -d /tmp/neo-XXXXXXXX)" || { echo "turn_exec: no private temp folder" >&2; exit 96; }
    fi
    chmod 700 "$_T" || exit 96
    # A file made here and then moved into the workspace keeps the rights it was
    # made with, so the service (it owns the workspace) is named on new ones.
    _S="$(stat -c %U "$HOME/.." 2>/dev/null)"
    [ -n "$_S" ] && setfacl -m "d:u:$_S:rwX,d:g::---,d:o::---" "$_T" 2>/dev/null || true
    export TMPDIR="$_T" TMP="$_T" TEMP="$_T"
    # sudo's secure_path can replace PATH: put this tree's bin/ (the `neo`
    # command, tools/neo_cli.py) back in front, as engine.with_neo_bin did.
    NEO_BIN="$(cd "$(dirname "$(readlink -f "${BASH_SOURCE[0]}")")/../bin" 2>/dev/null && pwd)"
    [ -n "$NEO_BIN" ] && export PATH="$NEO_BIN:${PATH:-/usr/bin:/bin}"
    unset NEO_TURN_RUN_AS ECHO_TURN_RUN_AS
    # The service cannot signal this account's processes: a run with a time
    # limit ends itself.
    case "${NEO_TURN_MAX_SECS:-}" in
        ''|*[!0-9]*) ;;
        *) exec timeout -k 10 "$NEO_TURN_MAX_SECS" "$TURN_CLI" "$@" ;;
    esac
    exec "$TURN_CLI" "$@"
fi

# Stop: neo/core/turn_user.stop_account names the processes; only this account
# may signal them, and it can signal nobody else's.
if [ "${1:-}" = "--inner-stop" ]; then
    SIG="${2:-}"; shift 2 || exit 96
    case "$SIG" in TERM|KILL) ;; *) exit 96 ;; esac
    for p in "$@"; do
        case "$p" in ''|*[!0-9]*|0*|1) exit 96 ;; esac
    done
    for p in "$@"; do kill -s "$SIG" "$p" 2>/dev/null; done
    exit 0
fi

# A process may refuse to be looked at even by its own account. Then its folder
# is empty, as it is for a thread that has ended: only the second is no doubt.
# Builtins only: what is asked here is asked of very many.
runs() {
    local l=""
    { IFS= read -r -d '' l < "$1/stat"; } 2>/dev/null
    [ -n "$l" ] || return 1
    l="${l##*) }"
    case "$l" in Z*|X*|x*) return 1 ;; esac
    return 0
}

# The same for one thread's folder: only what works in it, looked up here
# because nobody but this account can see that. 94: something works there.
# 93: not everything could be looked at, so nobody may read "nothing there".
# 92: all were asked, and something does not let anybody see where it works.
if [ "${1:-}" = "--inner-stop-in" ]; then
    SIG="${2:-}"; DIR="${3:-}"; shift 3 || exit 96
    case "$SIG" in TERM|KILL|CHECK) ;; *) exit 96 ;; esac
    case "$DIR" in */|*/.|*/..|*/./*|*/../*|*//*) exit 96 ;; /?*/?*) ;; *) exit 96 ;; esac
    for p in "$@"; do
        case "$p" in ''|*[!0-9]*|0*|1) exit 96 ;; esac
    done
    inside() { case "$1" in "$DIR"|"$DIR"/*) return 0 ;; esac; return 1; }
    # One look for all of them: a program per process would take too long.
    # A first thread that has ended shows no folder; then the others do.
    look() { find "$@" -maxdepth 0 -printf '%p\0%l\0' 2>/dev/null; }
    THERE=(); SILENT=(); PATHS=(); UNSEEN=0; HIDDEN=0
    declare -A SEEN=()
    # Asked about, got no answer, and still there: the look itself failed.
    unseen() { for at in "$@"; do
        [ -n "${SEEN[$at]:-}" ] || [ ! -e "${at%/cwd}" ] || { UNSEEN=1; return; }
    done; }
    for p in "$@"; do PATHS+=("/proc/$p/cwd"); done
    [ $# -gt 0 ] || exit 0
    while IFS= read -r -d '' at && IFS= read -r -d '' cwd; do
        SEEN[$at]=1; p="${at#/proc/}"; p="${p%%/*}"
        if inside "$cwd"; then THERE+=("$p"); elif [ -z "$cwd" ]; then SILENT+=("$p"); fi
    done < <(look "${PATHS[@]}")
    unseen "${PATHS[@]}"
    for p in "${SILENT[@]}"; do
        PATHS=("/proc/$p/task/"*/cwd); FOUND=0
        while IFS= read -r -d '' at && IFS= read -r -d '' cwd; do
            SEEN[$at]=1
            if inside "$cwd"; then THERE+=("$p"); FOUND=1; break; fi
            [ -n "$cwd" ] || { runs "${at%/cwd}" && HIDDEN=1; }
        done < <(look "${PATHS[@]}")
        [ "$FOUND" = 1 ] || unseen "${PATHS[@]}"
    done
    [ "${#THERE[@]}" -gt 0 ] || {
        [ "$UNSEEN" = 0 ] || exit 93
        [ "$HIDDEN" = 0 ] || exit 92
        exit 0
    }
    [ "$SIG" = CHECK ] || kill -s "$SIG" "${THERE[@]}" 2>/dev/null
    exit 94
fi

# Where each of these works, as "pid NUL folder NUL". An empty folder: it does not
# let anybody see, or it has file system views of its own, where a folder's name
# says nothing. 93: the look itself failed.
if [ "${1:-}" = "--inner-where" ]; then
    shift
    for p in "$@"; do
        case "$p" in ''|*[!0-9]*|0*|1) exit 96 ;; esac
    done
    [ $# -gt 0 ] || exit 0
    declare -A CWD=() NS=() SEEN=()
    PATHS=("/proc/$$/ns/mnt")
    for p in "$@"; do PATHS+=("/proc/$p/cwd" "/proc/$p/ns/mnt"); done
    while IFS= read -r -d '' at && IFS= read -r -d '' to; do
        p="${at#/proc/}"; p="${p%%/*}"
        case "$at" in
            */cwd) SEEN[$p]=1; CWD[$p]="$to" ;;
            *) NS[$p]="$to" ;;
        esac
    done < <(find "${PATHS[@]}" -maxdepth 0 -printf '%p\0%l\0' 2>/dev/null)
    [ -n "${NS[$$]:-}" ] || exit 93
    BAD=0
    for p in "$@"; do
        cwd="${CWD[$p]:-}"; ns="${NS[$p]:-}"
        if [ -z "$cwd" ]; then              # its first thread has ended: ask the others
            RUNS=0
            while IFS= read -r -d '' at && IFS= read -r -d '' to; do
                t="${at#/proc/$p/task/}"; t="${t%%/*}"
                case "$at" in
                    */cwd) SEEN[$p]=1
                           if [ -n "$to" ]; then cwd="$to"
                           elif runs "/proc/$p/task/$t"; then RUNS=1; fi ;;
                    *) [ -z "$to" ] || ns="$to" ;;
                esac
            done < <(find "/proc/$p/task/"*/cwd "/proc/$p/task/"*/ns/mnt \
                          -maxdepth 0 -printf '%p\0%l\0' 2>/dev/null)
            [ -n "$cwd" ] || [ "$RUNS" = 1 ] || {
                [ -n "${SEEN[$p]:-}" ] || ! runs "/proc/$p" || BAD=1
                continue
            }
        fi
        [ "$ns" = "${NS[$$]}" ] || cwd=""
        printf '%s\0%s\0' "$p" "$cwd"
    done
    [ "$BAD" = 0 ] || exit 93
    exit 0
fi

# Everything of this account in one step, which nothing can slip through by
# starting the next process and ending itself. --inner-any only asks; 94: there is
# something. This reaches all the caller may signal, so it has to be the
# account that was named, by the system's own list and with builtins only.
if [ "${1:-}" = "--inner-stop-all" ] || [ "${1:-}" = "--inner-any" ]; then
    ME=""
    while IFS=: read -r n _ u _; do
        [ "$u" != "$EUID" ] || ME="$ME$n:"
    done < /etc/passwd
    [ -n "${2:-}" ] && [ "$ME" = "$2:" ] && [ "$EUID" -gt 0 ] || exit 95
    if [ "$1" = "--inner-any" ]; then
        kill -s 0 -- -1 2>/dev/null && exit 94
        exit 0
    fi
    for _ in 1 2 3 4 5 6 7 8 9 10; do
        kill -s KILL -- -1 2>/dev/null || exit 0
        read -r -t 0.1 _ < <(:) || true
    done
    exit 94
fi

# Of this account's crontab only the lines on the input stay on, written as they
# are there: they start the background jobs of open threads. A line is matched by the
# mark at its end. Everything else becomes a comment, as in --inner-cron-off.
if [ "${1:-}" = "--inner-cron-keep" ]; then
    [ -n "${2:-}" ] && [ "$(id -un 2>/dev/null)" = "$2" ] || exit 95
    MARK="${3:-}"
    [ -n "$MARK" ] || exit 96
    command -v crontab >/dev/null 2>&1 || exit 0
    # tools/detach.py ensure_cron takes the same lock. Whoever holds it for ever
    # must not be able to stop this.
    { exec 9>>"/tmp/neo-detach-cron-$EUID.lock" && flock -w 1 9; } 2>/dev/null
    if ! TAB="$(LC_ALL=C crontab -l 2>&1)"; then
        case "$TAB" in *"no crontab"*|*"not allowed"*) exit 0 ;; esac
        echo "crontab: $TAB" >&2; exit 95
    fi
    declare -A KEEP=()
    while IFS= read -r l; do KEEP["${l##*"$MARK"}:"]="$l"; done
    NEW=""
    while IFS= read -r l; do
        case "$l" in
            *"$MARK"*) k="${l##*"$MARK"}"; w="${KEEP["$k:"]:-}" ;;
            *) w="" ;;
        esac
        # Switched off when its thread was not open yet: on again.
        if [ -n "$w" ] && [ "$l" = "#removed# $w" ]; then NEW+="$w"$'\n'; KEEP["$k:"]=""
        elif [[ "$l" =~ ^[[:space:]]*(#|$) ]]; then NEW+="$l"$'\n'
        elif [ -n "$w" ]; then NEW+="$w"$'\n'; KEEP["$k:"]=""
        else NEW+="#removed# $l"$'\n'; fi
    done <<< "$TAB"
    [ "$NEW" = "$TAB"$'\n' ] || printf '%s' "$NEW" | crontab - || exit 95
    exit 0
fi

# Switch off every line of this account's crontab. The lines stay, as comments.
# Named twice on purpose: it must never edit the crontab of anybody else.
if [ "${1:-}" = "--inner-cron-off" ]; then
    [ -n "${2:-}" ] && [ "$(id -un 2>/dev/null)" = "$2" ] || exit 95
    command -v crontab >/dev/null 2>&1 || exit 0
    if ! TAB="$(LC_ALL=C crontab -l 2>&1)"; then
        case "$TAB" in *"no crontab"*|*"not allowed"*) exit 0 ;; esac
        echo "crontab: $TAB" >&2; exit 95
    fi
    printf '%s\n' "$TAB" | grep -q '^[[:space:]]*[^#[:space:]]' || exit 0
    printf '%s\n' "$TAB" | sed 's/^[[:space:]]*[^#[:space:]]/#removed# &/' | crontab - || exit 95
    exit 0
fi

: "${RUN_AS:?NEO_TURN_RUN_AS unset — refusing to run a turn as the worker}"
SELF="$(readlink -f "${BASH_SOURCE[0]}")"
# Never the worker itself: root, the configured service user (NEO_USER, else
# the layout's, else neo) or whoever is running this stage.
_LAYOUT="$(dirname "$(dirname "$SELF")")/.neo-layout"
_SVC="${NEO_USER:-}"
if [ -z "$_SVC" ] && [ -r "$_LAYOUT" ]; then
    _SVC="$(sed -n 's/^[[:space:]]*NEO_USER[[:space:]]*=[[:space:]]*//p' "$_LAYOUT" | tail -n 1 | tr -d "\"'")"
fi
_SVC="${_SVC:-neo}"
if [ "$RUN_AS" = root ] || [ "$RUN_AS" = "$_SVC" ] || [ "$RUN_AS" = "$(id -un 2>/dev/null)" ]; then
    echo "turn_exec: refusing to run as $RUN_AS" >&2; exit 97
fi
if [ "${1:-}" = "--stop" ]; then
    shift
    exec sudo -n -u "$RUN_AS" -- "$SELF" --inner-stop "$@"
fi
if [ "${1:-}" = "--stop-in" ]; then
    shift
    exec sudo -n -u "$RUN_AS" -- "$SELF" --inner-stop-in "$@"
fi
if [ "${1:-}" = "--where" ]; then
    shift
    exec sudo -n -u "$RUN_AS" -- "$SELF" --inner-where "$@"
fi
if [ "${1:-}" = "--stop-all" ] || [ "${1:-}" = "--any" ]; then
    exec sudo -n -u "$RUN_AS" -- "$SELF" "--inner-${1#--}" "$RUN_AS"
fi
if [ "${1:-}" = "--cron-keep" ]; then
    shift
    exec sudo -n -u "$RUN_AS" -- "$SELF" --inner-cron-keep "$RUN_AS" "$@"
fi
if [ "${1:-}" = "--cron-off" ]; then
    exec sudo -n -u "$RUN_AS" -- "$SELF" --inner-cron-off "$RUN_AS"
fi
# These hold what the person wrote. sudo logs its command line, and the journal keeps
# it with every line sudo writes, so they cross in the environment and the log only
# says that a turn started. The "=": sudo drops a value that starts with "()".
export NEO_TURN_ARGC=$#
for ((i = 1; i <= $#; i++)); do export "NEO_TURN_ARG_$i==${!i}"; done
exec sudo -n -u "$RUN_AS" --preserve-env -- "$SELF" --inner
