#!/usr/bin/env bash
# Install (or refresh) the Neo OS lane on a server built from a git checkout:
#   sudo NEO_DATA=<state dir> bash tools/os_lane_install.sh [app-user]
#   (app user defaults to $NEO_USER, else neo; NEO_DATA may come from
#   $NEO_HOME/.neo-layout instead)
#
# Gives Settings > Updates a working "Apply security updates now" and
# "Restart server" without any sudo grant: the app drops a request file, a
# root path unit acts on it. Packaged instances don't need this; their
# neo-updater already does the same job.
#
# What lands where:
#   /usr/local/lib/neo-os-lane/neo_update.py   root:root 0755, a COPY (the repo is
#                                              writable by the app user; root never
#                                              runs it from there)
#   $NEO_DATA/os-lane/                         root:<app-user> 2770, the request drop
#   /etc/systemd/system/neo-os-lane.{path,service}   rendered from tools/neo-os-lane.*
# Idempotent. Re-run after a promotion that changes neo/install/neo_update.py.
set -euo pipefail
[ "$(id -u)" = 0 ] || { echo "run as root: sudo bash $0" >&2; exit 1; }
NEO_HOME="${NEO_HOME:-$(cd "$(dirname "$0")/.." && pwd)}"
# shellcheck disable=SC1091
[ -f "$NEO_HOME/.neo-layout" ] && . "$NEO_HOME/.neo-layout"
NEO_DATA="${NEO_DATA:?set NEO_DATA (or write it to $NEO_HOME/.neo-layout)}"
APP_USER="${1:-${NEO_USER:-neo}}"
getent group "$APP_USER" >/dev/null || { echo "no group named $APP_USER" >&2; exit 1; }
HERE="$NEO_HOME/tools"
SRC="$NEO_HOME/neo/install/neo_update.py"
[ -f "$SRC" ] || { echo "missing $SRC" >&2; exit 1; }
case "$NEO_DATA" in /*) ;; *) echo "NEO_DATA must be absolute: $NEO_DATA" >&2; exit 1 ;; esac
case "$NEO_DATA" in *[@\|\&]*) echo "NEO_DATA has characters this script will not render: $NEO_DATA" >&2; exit 1 ;; esac

render() {  # render <template> <dest>
    local tmp; tmp="$(mktemp)"
    sed "s|@NEO_DATA@|$NEO_DATA|g" "$1" > "$tmp"
    install -o root -g root -m 0644 "$tmp" "$2"
    rm -f "$tmp"
}

install -d -o root -g root -m 0755 /usr/local/lib/neo-os-lane
install -o root -g root -m 0755 "$SRC" /usr/local/lib/neo-os-lane/neo_update.py
[ -d "$NEO_DATA" ] || { echo "no such directory: $NEO_DATA (run the installer first)" >&2; exit 1; }
# $NEO_DATA is the app user's, so "os-lane" can be a link to any folder of the server.
# Make and hand over the folder itself, never what a link of that name points to.
python3 -I - "$NEO_DATA" "$APP_USER" <<'PY'
import grp, os, sys
data = os.open(sys.argv[1], os.O_RDONLY | os.O_DIRECTORY)
try:
    os.mkdir("os-lane", 0o700, dir_fd=data)
except FileExistsError:
    pass
try:
    lane = os.open("os-lane", os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=data)
except OSError as e:
    sys.exit(f"{sys.argv[1]}/os-lane is not a plain folder ({e.strerror}); remove it and run this again")
os.fchown(lane, 0, grp.getgrnam(sys.argv[2]).gr_gid)
os.fchmod(lane, 0o2770)
PY
render "$HERE/neo-os-lane.path" /etc/systemd/system/neo-os-lane.path
render "$HERE/neo-os-lane.service" /etc/systemd/system/neo-os-lane.service
systemctl daemon-reload
systemctl enable --now neo-os-lane.path
echo "neo-os-lane installed for $APP_USER (data $NEO_DATA): $(systemctl is-active neo-os-lane.path)"
