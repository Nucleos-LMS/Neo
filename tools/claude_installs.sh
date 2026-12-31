#!/usr/bin/env bash
# Which `claude` is Neo actually running, and do the installs agree?
#
# WHY: prod had THREE installs of the same tool and an upgrade
# updated the one nobody used.
#
#   /usr/local/bin/claude        259MB standalone ELF, v2.1.207
#                                — first on PATH, so `claude --version` reported
#                                  2.1.207 no matter what else was upgraded
#   /usr/bin/claude              npm global — the one `npm i -g` updates
#   ~root/.local/bin/claude      native install, root-only, and the one
#                                CLAUDE_BIN points at: what Neo ACTUALLY spawns
#
# So "did the upgrade take?" was unanswerable: the version you could see, the
# version you updated, and the version that ran were three different numbers.
# Two installs is legitimate here — root-run services use the native one, and
# the service user cannot traverse root's home so it needs a PATH copy — but they have
# to AGREE, and the one that matters is whichever CLAUDE_BIN names.
#
# Exit 0 = the binary Neo spawns matches every other install found.
# Exit 1 = they disagree (or the CLAUDE_BIN target is missing/not executable).
set -uo pipefail

# The instance env file: NEO_ENV_FILE, else $NEO_DATA/neo.env
# (neo.core.paths.env_file()).
NEO_HOME="${NEO_HOME:-$(cd "$(dirname "$0")/.." && pwd)}"
# shellcheck disable=SC1091
[ -f "$NEO_HOME/.neo-layout" ] && . "$NEO_HOME/.neo-layout"
if [ -z "${NEO_ENV_FILE:-}" ]; then
    NEO_DATA="${NEO_DATA:?set NEO_DATA (or write it to $NEO_HOME/.neo-layout) or NEO_ENV_FILE}"
fi
ENV_FILE="${NEO_ENV_FILE:-$NEO_DATA/neo.env}"
SVC_USER="${NEO_USER:-neo}"
ROOT_HOME="$(getent passwd root | cut -d: -f6 || true)"
SVC_HOME="$(getent passwd "$SVC_USER" | cut -d: -f6 || true)"

_ver() {  # path -> version string, or "" when unusable
    [ -x "$1" ] || return 0
    "$1" --version 2>/dev/null | head -1 | awk '{print $1}'
}

# The authority: what Neo spawns. runner._resolve_claude_bin prefers
# CLAUDE_BIN, so read it the same way — never guess from PATH.
spawned=""
if [ -r "$ENV_FILE" ]; then
    spawned=$(grep -h '^CLAUDE_BIN=' "$ENV_FILE" 2>/dev/null | tail -1 \
              | cut -d= -f2- | tr -d '"'"'"'' | tr -d ' ')
fi
[ -n "$spawned" ] || spawned=$(command -v claude || true)

echo "claude installs on $(hostname):"
seen_versions=""
checked=""   # set -u: must exist before the loop reads it
for p in /usr/local/bin/claude /usr/bin/claude \
         ${ROOT_HOME:+"$ROOT_HOME/.local/bin/claude"} \
         ${SVC_HOME:+"$SVC_HOME/.local/bin/claude"} \
         "$HOME/.local/bin/claude" "$spawned"; do
    [ -n "$p" ] && [ -e "$p" ] || continue
    case " $checked " in *" $p "*) continue ;; esac
    checked="${checked:-} $p"
    v=$(_ver "$p")
    tgt=$(readlink -f "$p" 2>/dev/null)
    mark=""
    [ "$p" = "$spawned" ] && mark="   <-- CLAUDE_BIN: what Neo spawns"
    printf "  %-32s %-12s %s%s\n" "$p" "${v:-unreadable}" "$tgt" "$mark"
    [ -n "$v" ] && seen_versions="$seen_versions $v"
done

if [ ! -x "$spawned" ]; then
    echo "FAIL: CLAUDE_BIN ($spawned) is missing or not executable." >&2
    exit 1
fi

# WHO CAN REACH EACH ONE is the thing that actually bit us. Most neo-*
# services run as the service user ($NEO_USER) and some as root, and
# runner._resolve_claude_bin picks the first binary the CURRENT user can
# execute — so a CLAUDE_BIN under root's home serves only the root services and
# the rest silently resolve elsewhere. Inferred from the path rather than by
# sudo-ing around, so this works from any account.
_reach() {
    if [ -n "$ROOT_HOME" ] && [ "$ROOT_HOME" != / ] && [ "${1#"$ROOT_HOME"/}" != "$1" ]; then
        echo "root only  (the User=$SVC_USER services CANNOT use this)"
    elif [ -n "$SVC_HOME" ] && [ "$SVC_HOME" != / ] && [ "${1#"$SVC_HOME"/}" != "$1" ]; then
        echo "$SVC_USER only  (root services do not resolve here first)"
    else
        echo "shared     (root and $SVC_USER both)"
    fi
}
echo ""
echo "reachability:"
for p in $checked; do
    printf "  %-32s %s\n" "$p" "$(_reach "$p")"
done

case "$(_reach "$spawned")" in
    shared*) ;;
    *)
        echo ""
        echo "NOTE: CLAUDE_BIN ($spawned) is not reachable by every service user," >&2
        echo "  so the surfaces that cannot read it fall back to another binary." >&2
        ;;
esac

want=$(_ver "$spawned")
for v in $seen_versions; do
    if [ "$v" != "$want" ]; then
        echo "" >&2
        echo "DRIFT: installs disagree. Neo runs $want; another install is $v." >&2
        echo "  The version you SEE on PATH is not necessarily the one that runs." >&2
        echo "  Native install:  sudo $spawned update" >&2
        echo "  npm install:     sudo npm i -g @anthropic-ai/claude-code@latest" >&2
        exit 1
    fi
done
echo ""
echo "OK: every install agrees at $want (and that is what Neo spawns)."
