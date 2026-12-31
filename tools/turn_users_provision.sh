#!/usr/bin/env bash
# ROOT, ONE TIME: create the pool of unprivileged accounts Neo runs
# every turn as (super admins' too), and the one sudoers line that lets the worker
# switch to them. Idempotent — re-run to grow the pool. (neo/install/install.sh
# does the same on a fresh install with --turn-pool; this is the stand-alone
# form for an existing box.)
#
#   sudo bash tools/turn_users_provision.sh            # 32 accounts
#   sudo bash tools/turn_users_provision.sh 64         # grow to 64
#
# What it does and nothing else:
#   * group $NEO_TURN_GROUP (default neo-turns); users
#     ${NEO_TURN_USER_PREFIX}01..NN (default neo-turn-; system, nologin, no
#     home — HOME lives inside each task's workspace, see neo/core/turn_user.py);
#   * /etc/sudoers.d/neo-turn-users, validated with visudo before install:
#       <service user> ALL=(%<group>) NOPASSWD:SETENV: <repo>/tools/turn_exec.sh
#   * /usr/local/lib/neo-turn-stop (tools/turn_stop_root.py next to this script, owned
#     by root) and its line in the same file: how Neo stops what such an account runs
#     when that work tries to end the stop first;
#   * prints the pool. Neo picks it up on the next session create — no
#     restart, no env edit (NEO_TURN_USERS defaults to auto).
#
# The service user is NEO_USER, else the NEO_USER in this tree's .neo-layout,
# else neo.
set -euo pipefail
N="${1:-32}"
REPO="${NEO_REPO_DIR:-${NEO_HOME:-$(cd "$(dirname "$(readlink -f "$0")")/.." && pwd)}}"
_LAYOUT_USER=""
if [ -r "$REPO/.neo-layout" ]; then
    _LAYOUT_USER="$(sed -n 's/^[[:space:]]*NEO_USER[[:space:]]*=[[:space:]]*//p' "$REPO/.neo-layout" | tail -n 1 | tr -d "\"'")"
fi
WORKER="${NEO_USER:-${_LAYOUT_USER:-neo}}"
GROUP="${NEO_TURN_GROUP:-neo-turns}"
PREFIX="${NEO_TURN_USER_PREFIX:-neo-turn-}"
WRAPPER="$REPO/tools/turn_exec.sh"

[ "$(id -u)" = 0 ] || { echo "run as root: sudo bash $0" >&2; exit 2; }
[ -x "$WRAPPER" ] || { echo "missing or not executable: $WRAPPER" >&2; exit 2; }
id "$WORKER" >/dev/null 2>&1 || { echo "no such worker user: $WORKER" >&2; exit 2; }
command -v setfacl >/dev/null || { echo "install acl: apt-get install -y acl" >&2; exit 2; }

getent group "$GROUP" >/dev/null || groupadd --system "$GROUP"
for i in $(seq -f '%02g' 1 "$N"); do
    u="${PREFIX}$i"
    if ! id "$u" >/dev/null 2>&1; then
        useradd --system --no-create-home --shell /usr/sbin/nologin \
                --gid "$GROUP" --comment "Neo turn sandbox $i" "$u"
    fi
done

HELPER="$(dirname "$(readlink -f "$0")")/turn_stop_root.py"
[ -f "$HELPER" ] || { echo "missing: $HELPER" >&2; exit 2; }
STOP=/usr/local/lib/neo-turn-stop
install -m 0755 -o root -g root "$HELPER" "$STOP.new"
mv -f "$STOP.new" "$STOP"

SUDOERS=/etc/sudoers.d/neo-turn-users
TMP="$(mktemp)"
printf '# Neo turn isolation (tools/turn_users_provision.sh). The worker may\n# become any pool account ONLY through the wrapper, env preserved.\n%s ALL=(%%%s) NOPASSWD:SETENV: %s\n# Stopping what such an account runs.\n%s ALL=(root) NOPASSWD: %s %s *\n' \
    "$WORKER" "$GROUP" "$WRAPPER" "$WORKER" "$STOP" "$GROUP" > "$TMP"
visudo -cf "$TMP" >/dev/null
install -m 0440 -o root -g root "$TMP" "$SUDOERS"
rm -f "$TMP"

# The pool users carry $GROUP as their PRIMARY group, so the group row's
# member list (field 4) is empty for them — count passwd rows by gid instead.
GID="$(getent group "$GROUP" | cut -d: -f3)"
echo "pool: $(getent passwd | awk -F: -v gid="$GID" '$4 == gid' | wc -l) accounts in $GROUP"
echo "sudoers: $SUDOERS"
echo "verify:  sudo setsid -w runuser -u $WORKER -- sudo -n -u ${PREFIX}01 --preserve-env -- $WRAPPER --inner --version </dev/null 2>&1 | cat -v"
