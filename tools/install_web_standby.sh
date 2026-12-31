#!/usr/bin/env bash
# One-time, as root: zero-downtime promotions.
#
#   sudo bash tools/install_web_standby.sh            # install
#   sudo bash tools/install_web_standby.sh --rollback # undo (back to 127.0.0.1:8443)
#
# 1. /etc/nginx/conf.d/neo-web-upstream.conf — the `neo_web` upstream
#    (primary :8443, standby :8444 as backup).
# 2. Every `proxy_pass http://127.0.0.1:8443` in the neo site and the
#    managed conf becomes `proxy_pass http://neo_web` (URI suffixes kept).
#    Backups are taken; `nginx -t` red -> every file restored, no reload.
# 3. The standby unit (neo-web-standby), RENDERED from the installed web unit so user, tree,
#    venv, EnvironmentFile and VULCAN_ENV match. Not enabled: only the
#    promotion engine starts and stops it.
#
# Safe in any order with a deploy: the engine (tools/neo_promote.py) uses
# the cutover only when BOTH the standby unit and this upstream exist, and
# the nginx generators emit `neo_web` only once the upstream file exists.
# Nothing is restarted; the web unit keeps running throughout.
set -euo pipefail

[ "$(id -u)" = 0 ] || { echo "run as root (sudo)" >&2; exit 1; }

NEO_HOME="${NEO_HOME:-$(cd "$(dirname "$0")/.." && pwd)}"
# Root runs files from this tree: never one with a local change in it (Neo's account
# writes those), nor one that another account can change.
NEO_HOME="$(readlink -f "$NEO_HOME")"
refuse() {
    echo "refusing: $1. Run it from the signed release instead: sudo bash /opt/neo/vendor/tools/install_web_standby.sh" >&2  # install-path-ok
    exit 1
}
case "$NEO_HOME" in *+local.*) refuse "$NEO_HOME has a local change in it" ;; esac
if [ -e "$NEO_HOME/MANIFEST.json" ]; then
    python3 -Ic 'import json,sys; sys.exit(1 if "local" in json.load(open(sys.argv[1])) else 0)' \
        "$NEO_HOME/MANIFEST.json" || refuse "$NEO_HOME has a local change in it, or its MANIFEST.json cannot be read"
fi
d="$NEO_HOME"
while :; do     # who owns a folder above can swap the whole tree
    [ "$(stat -c %u "$d")" = 0 ] && [ -z "$(find "$d" -maxdepth 0 -perm /022 ! -perm -1000)" ] \
        || refuse "another account can change $d"
    [ "$d" = / ] && break
    d="$(dirname "$d")"
done
for f in .neo-layout .venv neo tools; do
    [ -e "$NEO_HOME/$f" ] || continue
    odd="$(find -H "$NEO_HOME/$f" ! -type l \( ! -user 0 -o -perm /022 \) -print -quit)"
    [ -z "$odd" ] || refuse "another account can change $odd"
done
TREE="$NEO_HOME"
# shellcheck disable=SC1091
[ -f "$NEO_HOME/.neo-layout" ] && . "$NEO_HOME/.neo-layout"
NEO_HOME="$TREE"    # .neo-layout names `current`, which can be the tree with the local change
PY="$NEO_HOME/.venv/bin/python"
[ -x "$PY" ] || PY=python3
UPSTREAM_CONF=/etc/nginx/conf.d/neo-web-upstream.conf
SITE=/etc/nginx/sites-enabled/neo
MANAGED=/etc/nginx/conf.d/echo-managed.conf
STAMP="$(date -u +%Y%m%dT%H%M%SZ)"

WEB=neo-web
STANDBY=neo-web-standby
WEB_FILE="/etc/systemd/system/$WEB.service"

files=()
for f in "$SITE" "$MANAGED"; do [ -e "$f" ] && files+=("$(readlink -f "$f")"); done

restore() {
    for f in "${files[@]}"; do
        [ -e "$f.bak-zdt-$STAMP" ] && cp -a "$f.bak-zdt-$STAMP" "$f"
    done
}

if [ "${1:-}" = "--rollback" ]; then
    for f in "${files[@]}"; do
        cp -a "$f" "$f.bak-zdt-$STAMP"
        sed -i -E 's#proxy_pass http://neo_web(/|;)#proxy_pass http://127.0.0.1:8443\1#g' "$f"
    done
    mv "$UPSTREAM_CONF" "$UPSTREAM_CONF.removed-$STAMP" 2>/dev/null || true
    if ! nginx -t; then
        echo "nginx -t failed — restoring" >&2
        [ -e "$UPSTREAM_CONF.removed-$STAMP" ] && mv "$UPSTREAM_CONF.removed-$STAMP" "$UPSTREAM_CONF"
        restore; nginx -t; exit 1
    fi
    systemctl reload nginx
    systemctl stop "$STANDBY" 2>/dev/null || true
    rm -f "/etc/systemd/system/$STANDBY.service"
    systemctl daemon-reload
    echo "rolled back: nginx -> 127.0.0.1:8443, $STANDBY removed"
    exit 0
fi

[ -f "$WEB_FILE" ] || { echo "no $WEB_FILE — is the web unit installed?" >&2; exit 1; }

# 1 + 2: nginx, fail-and-restore.
had_upstream=0; [ -e "$UPSTREAM_CONF" ] && had_upstream=1
install -m 0644 -o root -g root "$NEO_HOME/tools/nginx/neo-web-upstream.conf" "$UPSTREAM_CONF"
for f in "${files[@]}"; do
    cp -a "$f" "$f.bak-zdt-$STAMP"
    sed -i -E 's#proxy_pass http://127\.0\.0\.1:8443(/|;)#proxy_pass http://neo_web\1#g' "$f"
done
if ! nginx -t; then
    echo "nginx -t failed — restoring every file, NOT reloading" >&2
    restore
    [ "$had_upstream" = 1 ] || rm -f "$UPSTREAM_CONF"
    nginx -t
    exit 1
fi

# 3: the standby unit (before the reload, so the backup exists the moment
# nginx starts naming it — it is simply refused until a promotion starts it).
"$PY" "$NEO_HOME/neo/core/units.py" --render-standby "$WEB_FILE" > "/etc/systemd/system/$STANDBY.service"
chmod 0644 "/etc/systemd/system/$STANDBY.service"
systemctl daemon-reload

systemctl reload nginx
left=$(grep -c 'proxy_pass http://127.0.0.1:8443' "${files[@]}" 2>/dev/null | awk -F: '{s+=$NF} END {print s+0}')
echo "installed: nginx -> upstream neo_web (8443 + backup 8444); $STANDBY rendered from $WEB_FILE"
echo "proxy_pass lines still pointing at 127.0.0.1:8443: $left (expect 0)"
echo "backups: *.bak-zdt-$STAMP"
