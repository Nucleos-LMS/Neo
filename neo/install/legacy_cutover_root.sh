#!/usr/bin/env bash
# legacy_cutover_root.sh: move an old source-checkout Neo box to a FRESH
# packaged install, carrying its data across. Design:
# no shims, no old paths kept, the box moves by a fresh reinstall, and that
# is proven on STAGING with a copy of prod data before prod.
#
#   sudo bash legacy_cutover_root.sh plan     --old-root DIR --artifact A --pubkey P [opts]
#   sudo bash legacy_cutover_root.sh cutover  --old-root DIR --artifact A --pubkey P [opts]
#   sudo bash legacy_cutover_root.sh rollback --old-root DIR
#   sudo bash legacy_cutover_root.sh preseed  --old-root DIR
#       OPTIONAL, run while the old box is still LIVE (any time before the
#       cutover, as often as you like): copies the old workspaces into
#       $NEO_DATA/workspaces with rsync -a, so the cutover's restore copies only
#       what changed since (it skips same-size+same-mtime files). Touches
#       nothing the old box uses. On a large box that is the bulk of the downtime.
#
#   --old-root DIR      the old checkout (the folder that holds the old bot folder)
#   --old-home DIR      the old service user's home (app records, jobs); discovered if omitted
#   --old-user NAME     the old OS service account (default: owner of --old-root)
#   --old-units GLOB    the old unit glob to stop/restore. Default: DISCOVERED,
#                       every unit file whose text (or drop-in) names --old-root
#                       or --old-home, plus <old-user>-app-*/-egr-*/-npr-* and
#                       their timers/paths. Old units may ALREADY be named
#                       neo-* yet run the old tree,
#                       so a name glob cannot tell old from new.
#   --source-creds DIR  the old credentials folder. Needed when it belongs to another
#                       user than the old settings that name it, or they do not name it;
#                       plan and cutover say so before anything is stopped
#   --no-archive        skip the tar of old root + old home (a large box may hold more than the
#                       disk can fit next to the restored copy). The old tree
#                       is never touched, so rollback does not need the archive;
#                       DB snapshots are still taken.
#   --artifact/--pubkey the signed release to install (neo/install/install.sh)
#   --domain HOST       passed to install.sh (the public host name)
#   --env staging|prod  default staging. prod REFUSES unless the staging
#                       proof file exists (see STAGING PROOF below)
#   --backup-dir DIR    where the pre-cutover archive goes (default /var/backups/neo-cutover)
#   --yes               no prompt
#   --drop-crontab      DEPRECATED, not needed: the old user's crontab is PORTED
#                       (neo/install/cron_port.py from the artifact: every job gets a
#                       verdict PORT/SPOOL/REPLACE/ROOT/DROP, printed by plan). Passing
#                       it SKIPS the port and just removes the old crontab (jobs stop).
#
# Nothing here deletes, edits or moves any old file. The old checkout, its
# .env files, its DBs and its credentials are READ and COPIED; rollback is
# "stop neo-*, start the old units again" because the old tree is untouched.
#
# ---------------------------------------------------------------- ORDER
#  0. STAGING: copy prod's backup archive (step 2 output) to the staging box,
#     unpack it so the old layout exists there, run `cutover --env staging`,
#     then the smoke list at the bottom. Success writes the STAGING PROOF:
#     /var/lib/neo/cutover-staging-proof.json (sha of the archive + results).
#     Copy that file to prod's backup dir; prod's run checks it.
#  1. PROD: `plan` (read-only), then `cutover --env prod` in a quiet window.
#
# ---------------------------------------------------------------- THE OLD OS USER
# The old service account is NOT renamed (usermod -l on a live account under
# running units, cron spool, sudoers grants and ~/.claude is how a box ends up
# half-owned). Plan:
#   * install.sh creates the new `neo` service user (NEO_USER) and neo-apps.
#   * restore writes the COPY as neo, so it is neo's. The old tree stays owned
#     by the old user, which is what makes rollback a restart.
#   * the old user's Claude login (~/.claude/.credentials.json) is COPIED to
#     ~neo/.claude/ (0600, never printed) so the new units can reach Claude
#     without a fresh `claude setup-token`. An old timer that copied them is NOT
#     carried over; neo's own auth path replaces it.
#   * the old account is LOCKED (usermod -L, shell nologin) only after the
#     14-day rollback window, and removed later with `userdel` WITHOUT -r.
#   Risks: (a) a cron entry or detached job under the old user keeps writing
#   to the OLD tree after cutover: step 5 lists and disables its crontab
#   (copied to the backup dir first). (b) a sudoers grant for the old units
#   stays usable: step 8 moves /etc/sudoers.d/<old-user>* aside after
#   visudo -c passes for the neo-* grant. (c) device pairing / the phone provider point at
#   the old hostname: the domain is unchanged, so they follow nginx.
set -euo pipefail
# Root's Python takes its code from the signed release, not from where these variables point.
unset ${!PYTHON@}

MODE="${1:-}"; shift || true
OLD_ROOT=""; OLD_HOME=""; OLD_USER=""; OLD_UNITS=""; SOURCE_CREDS=""
PORT_FAILED=0; ARTIFACT=""; PUBKEY=""; DOMAIN=""; ENV_MODE="staging"; YES=0; NO_ARCHIVE=0; DROP_CRONTAB=0
BACKUP_DIR="${NEO_CUTOVER_BACKUP:-/var/backups/neo-cutover}"   # install-path-ok
NEO_DATA="${NEO_DATA:-/var/lib/neo}"                            # install-path-ok
NEO_PREFIX="${NEO_PREFIX:-/opt/neo}"                            # install-path-ok
NEO_USER="${NEO_USER:-neo}"
STATE_ROOT="${NEO_APP_STATE_ROOT:-/var/lib}"                    # install-path-ok
while [ $# -gt 0 ]; do
  case "$1" in
    --old-root) OLD_ROOT="$2"; shift 2 ;;
    --old-home) OLD_HOME="$2"; shift 2 ;;
    --old-user) OLD_USER="$2"; shift 2 ;;
    --old-units) OLD_UNITS="$2"; shift 2 ;;
    --source-creds) SOURCE_CREDS="$2"; shift 2 ;;
    --artifact) ARTIFACT="$2"; shift 2 ;;
    --pubkey) PUBKEY="$2"; shift 2 ;;
    --domain) DOMAIN="$2"; shift 2 ;;
    --env) ENV_MODE="$2"; shift 2 ;;
    --backup-dir) BACKUP_DIR="$2"; shift 2 ;;
    --yes) YES=1; shift ;;
    --no-archive) NO_ARCHIVE=1; shift ;;
    --harden) HARDEN=1; shift ;;
    --drop-crontab) DROP_CRONTAB=1; shift ;;
    --admin-email) ADMIN_EMAIL="$2"; shift 2 ;;
    *) echo "unknown argument: $1" >&2; exit 2 ;;
  esac
done
die() { echo "REFUSED: $*" >&2; exit 3; }
step() { echo; echo "== $*"; }
# Text the old or the new account may have written: no control characters reach the terminal.
plain() {
  tr -d '\000' | { iconv -f UTF-8 -t UTF-8 -c 2>/dev/null || true; } \
    | LC_ALL=C sed $'s/\xc2[\x80-\x9f]/?/g; s/[\x01-\x08\x0b-\x1f\x7f]/?/g'
}
[ "$(id -u)" = 0 ] || die "run as root"
[ -n "$OLD_ROOT" ] && [ -d "$OLD_ROOT" ] || die "--old-root must be the old checkout"
case "$OLD_ROOT" in /*) ;; *) OLD_ROOT="$PWD/$OLD_ROOT" ;; esac     # as_old starts in another folder
if [ -z "$OLD_USER" ]; then
  OLD_USER="$(stat -c %U "$OLD_ROOT")"
  case "$OLD_USER" in root|UNKNOWN) die "$OLD_ROOT belongs to $OLD_USER, which is not the account the old install ran as. Name it with --old-user" ;; esac
fi
# What that account can change is read as that account, so it has to be one of its own.
if [ "$MODE" != rollback ]; then
  OLD_UID="$(id -u -- "$OLD_USER" 2>/dev/null || true)"
  [ -n "$OLD_UID" ] || die "there is no account $OLD_USER on this server: name the old one with --old-user"
  [ "$OLD_UID" != 0 ] || die "the old install ran as root: this move is only for one that ran as an account of its own (--old-user)"
fi
# The old account can swap a file or a folder of its own for a link at any moment, so root
# does not open its databases: this runs as that account, without root's settings or terminal.
as_old() {
  ( cd / && exec timeout -k 10 3600 setsid -w runuser -u "$OLD_USER" -- \
      env -i PATH=/usr/local/bin:/usr/bin:/bin LANG=C.UTF-8 "$@" ) </dev/null
}
OLD_HOME="${OLD_HOME:-$(getent passwd "$OLD_USER" | cut -d: -f6)}"
SYSD=/etc/systemd/system                                         # install-path-ok
STAMP="$(date -u +%Y%m%dT%H%M%SZ)"
BACKUP_DIR="$(realpath -m -- "$BACKUP_DIR")"     # step 5 reads it from another folder
LOG="$BACKUP_DIR/cutover-$STAMP.log"
mkdir -p "$BACKUP_DIR"; chmod 0700 "$BACKUP_DIR"
exec > >(tee -a "$LOG") 2>&1
HOST_ORIGIN="http://127.0.0.1"
# A cutover MOVES a live public box; it does not re-harden it. install.sh's
# hardening enables ufw allowing only OpenSSH (80/443 open only via --domain),
# which would cut a box that keeps its own public nginx off the web. Opt in
# with --harden once the box serves through neo's own access step.
HARDEN="${HARDEN:-0}"
SKIP_HARDEN_ARG=""; [ "$HARDEN" = 1 ] || SKIP_HARDEN_ARG="--skip-hardening"
# Without --domain the box keeps serving through its OWN public nginx, so
# install.sh must not auto-detect "direct" access (an sslip.io cert and a
# neo-public site claiming default_server on :80/:443).
ACCESS_ARG=""; [ -n "$DOMAIN" ] || ACCESS_ARG="--access private"
SPA_LINK="${NEO_CUTOVER_SPA_LINK:-/var/www/html/app}"            # install-path-ok

# The old units, by what they RUN, not by name (see --old-units).
old_unit_files() {
  if [ -n "$OLD_UNITS" ]; then
    systemctl list-unit-files --no-legend --plain "$OLD_UNITS" 2>/dev/null | awk '{print $1}'; return
  fi
  local f n b x
  for f in "$SYSD"/*.service; do
    [ -f "$f" ] || continue; n="$(basename "$f")"
    case "$n" in "$OLD_USER"-app-*|"$OLD_USER"-egr-*|"$OLD_USER"-npr-*) echo "$n"; continue ;; esac
    if grep -qsF -e "$OLD_ROOT" -e "$OLD_HOME/" "$f" "$SYSD/$n.d"/*.conf 2>/dev/null; then echo "$n"; fi
  done | while read -r n; do
    echo "$n"; b="${n%.service}"
    for x in timer path socket; do [ -f "$SYSD/$b.$x" ] && echo "$b.$x"; done; true
  done | sort -u
}
OLD_LIST=""
old_list() { [ -n "$OLD_LIST" ] || OLD_LIST="$(old_unit_files || true)"; printf '%s\n' "$OLD_LIST" | sed '/^$/d'; }
old_units_active() { old_list | while read -r u; do systemctl is-active -q "$u" && echo "$u"; done; true; }
old_units_enabled() { old_list | while read -r u; do [ "$(systemctl is-enabled "$u" 2>/dev/null)" = enabled ] && echo "$u"; done; true; }
# install.sh only installs an optional unit for a group named in --with, and
# its unit files are what step 7 enables. Without this the cutover started
# neo-web + neo-sessions and nothing else: "Unit file neo-slack.service does
# not exist" on a box whose old units ran Slack and voice.
# Old names do NOT follow the role; same table as step 7.
OPT_GROUP_UNITS="slack:neo-slack.service email:neo-email-poll.timer email:neo-email-poll.service
  email:neo-email-send.service email:neo-email-watchdog.service voice:neo-voice.service
  triage:neo-triage.timer monitor:neo-monitor.timer readai:neo-readai-sync.timer
  usage:neo-usage-report.service github:neo-github-token.timer reaper:neo-disk-reaper.service
  standby:neo-web-standby.service"
old_counterpart() {  # neo-<role>.<ext> -> the pre-rename old unit name
  local base="${1%.*}" ext="${1##*.}" role
  role="${base#neo-}"
  case "$role" in
    slack)       echo "$OLD_USER.$ext" ;;
    voice)       echo "$OLD_USER-voice-pipecat.$ext" ;;
    email-poll)  echo "$OLD_USER-email.$ext" ;;
    web-standby) echo "$OLD_USER-vulcan-standby.$ext" ;;
    *)           echo "$OLD_USER-$role.$ext" ;;
  esac
}
opt_groups() {  # $1 = file listing the old ENABLED units -> "slack,voice,..."
  local out="" pair g u
  for pair in $OPT_GROUP_UNITS; do
    g="${pair%%:*}"; u="${pair#*:}"
    case ",$out," in *",$g,"*) continue ;; esac
    grep -qx -e "$u" -e "$(old_counterpart "$u")" "$1" && out="$out,$g"
  done
  echo "${out#,}"
}
# Root is about to copy or rename in $NEO_DATA: while Neo's own account runs
# anything, it could swap a folder there for a link in the middle of that.
quiet_neo() {
  ! id -u "$NEO_USER" >/dev/null 2>&1 || ! pgrep -u "$NEO_USER" >/dev/null \
    || die "$NEO_USER still has running processes: stop them first (systemctl stop 'neo-*'; pgrep -lu $NEO_USER)"
}
# A preseed by an older version of this script left the old owners on the copy.
own_workspaces() {
  local w="$NEO_DATA/workspaces"
  [ ! -e "$w" ] || [ "$(stat -c %U -- "$w")" = "$NEO_USER" ] \
    || die "$w does not belong to $NEO_USER: move it away first (mv -T $w $w.old), then preseed again"
}
# The backup folder, Neo's data and Neo's code can each be on a disk of their own. Each
# disk must hold what is put on it, all of it when it is one disk, before anything stops.
rooms() {  # KB of the archive, of restore's copy of the files, of the database snapshots
  local archive="$1" copy="$2" snap="$3" d k need free min disk="" what where p
  local -A sum=() at=() for_=()
  while read -r what k where; do
    d="$(disk_of "$where")"
    [ -n "${at[$d]:-}" ] || { at[$d]="$where"; disk="$disk $d"; }
    if [ "$what" = install ]; then   # its 20G is what must be free, not what it uses: not on top
      for_[$d]="$k"
    else
      sum[$d]=$(( ${sum[$d]:-0} + k ))
    fi
  done <<ROOMS
backup $(( archive + snap )) $BACKUP_DIR
data $(( copy + 3 * snap + 262144 )) $NEO_DATA
install $(( 20 * 1024 * 1024 + 512 * 1024 )) $NEO_PREFIX
install $(( 20 * 1024 * 1024 + 512 * 1024 )) /
ROOMS
  for d in $disk; do
    need="${sum[$d]:-0}"; min="${for_[$d]:-0}"
    # install.sh looks at / after the backup is on it
    if [ "$min" -gt 0 ]; then
      if [ "$d" = "$(disk_of "$BACKUP_DIR")" ]; then min=$(( min + archive + snap )); fi
      if [ "$need" -lt "$min" ]; then need="$min"; fi
    fi
    p="$(realpath -m -- "${at[$d]}")"; while [ ! -e "$p" ]; do p="$(dirname -- "$p")"; done
    free="$(df -k --output=avail -- "$p" | tail -1 | tr -d ' ')"
    [ "$free" -gt "$need" ] || die "need ~$((need/1024)) MB free on the disk of ${at[$d]} (backup in $BACKUP_DIR, data in $NEO_DATA, code in $NEO_PREFIX; install.sh wants 20G free), have $((free/1024)) MB. Nothing was stopped or changed"
    echo "  disk of ${at[$d]}: need ~$((need/1024)) MB, have $((free/1024)) MB: ok"
  done
}
disk_of() { local p; p="$(realpath -m -- "$1")"; while [ ! -e "$p" ]; do p="$(dirname -- "$p")"; done; stat -c %d -- "$p"; }
aside_after_rollback() {
  # A cutover AFTER a rollback: the first cutover's restore marker is
  # still in $NEO_DATA and its DBs took writes while neo-* ran, so restore
  # refuses ("changed since the last restore"). After a rollback the OLD box is
  # the truth again: rename those DBs aside (kept, no extra disk) and clear
  # their marker entries so the old box's data is imported fresh. Files are
  # re-synced in place (identical bytes are skipped).
  # The record is in $NEO_PREFIX, root's own, and with the data; a release before
  # that kept only the second.
  quiet_neo
  local mark="" m
  for m in "$NEO_PREFIX/restore-applied.json" "$NEO_DATA/restore-applied.json"; do
    [ ! -L "$m" ] || die "$m is a link: remove it first"
    if [ -z "$mark" ] && [ -f "$m" ] && [ "$(stat -c %u -- "$m")" = 0 ]; then mark="$m"; fi
  done
  if [ -n "$mark" ]; then
    echo "  a previous cutover's restore is in $NEO_DATA (rolled back since): its DBs move aside as *.rolled-back-$STAMP"
    cp -a "$mark" "$BACKUP_DIR/restore-applied.json.$STAMP"
    python3 -I - "$mark" "$NEO_DATA" "$STAMP" "$NEO_PREFIX/restore-applied.json" "$NEO_DATA/restore-applied.json" <<'PYM'
import json, os, sys
mark, data, stamp = sys.argv[1:4]
marks = sys.argv[4:]
m = json.load(open(mark))
names = sorted({**m.get("dbs", {}), **m.get("unfinished", {})})
for name in names:
    if name == "voice/state.db":         # the one in a folder of its own
        if os.path.islink(os.path.join(data, "voice")):
            sys.exit("REFUSED: %s/voice is a link: remove it first" % data)
    elif name in ("", ".", "..") or name != os.path.basename(name):
        sys.exit("REFUSED: %s names a database outside %s: %r" % (mark, data, name))
for name in names:
    db = os.path.join(data, name)
    for sfx in ("", "-wal", "-shm"):
        if os.path.exists(db + sfx):
            os.rename(db + sfx, "%s%s.rolled-back-%s" % (db, sfx, stamp))
    print("    %s -> %s.rolled-back-%s" % (name, name, stamp))
m["dbs"] = {}
m["unfinished"] = {}
for one in marks:
    if not os.path.lexists(one):
        continue
    tmp = one + ".tmp"
    if os.path.lexists(tmp):
        os.unlink(tmp)
    with open(tmp, "x") as f:            # "x" never writes through a link
        json.dump(m, f)
    os.replace(tmp, one)
PYM
  fi
  # That cutover was cut off in the middle of its restore, and Neo does not start or
  # install since. What it had put in place has just moved aside, and all of it comes again.
  rm -f -- "$NEO_PREFIX/restore-not-finished.json"
}
neo_restore() { /usr/local/bin/neo-setup restore --from-legacy "$OLD_ROOT" --old-home "$OLD_HOME" --service-user "$NEO_USER" ${SOURCE_CREDS:+--source-creds "$SOURCE_CREDS"} "$@"; }

# ---------------------------------------------------------------- rollback
if [ "$MODE" = preseed ]; then
  step "preseed: old workspaces -> $NEO_DATA/workspaces while the old box stays live"
  SRC_WS="$OLD_ROOT/slackbot/workspaces"
  [ -d "$SRC_WS" ] || die "no $SRC_WS"
  { [ -f "$NEO_PREFIX/restore-applied.json" ] || [ -f "$NEO_DATA/restore-applied.json" ]; } && echo "  (a restore marker is here: this box was cut over before; preseed only refreshes files)"
  quiet_neo
  [ ! -L "$NEO_DATA/workspaces" ] || die "$NEO_DATA/workspaces is a link: remove it first"
  # The copy is written as $NEO_USER: that account owns the folder, so root would follow a
  # link there. Before the install the account is made here, just as install.sh makes it.
  id -u "$NEO_USER" >/dev/null 2>&1 || useradd --system --home-dir "$NEO_DATA/home" --no-create-home \
    --shell /bin/bash --comment "Neo service" "$NEO_USER"
  install -d -m 0711 -o "$NEO_USER" -g "$NEO_USER" "$NEO_DATA"
  own_workspaces
  setsid -w runuser -u "$NEO_USER" -- mkdir -p "$NEO_DATA/workspaces" </dev/null
  need=$( (du -sb "$SRC_WS" 2>/dev/null || true) | cut -f1); need=${need:-0};  # files come and go meanwhile
  have=$(df -B1 --output=avail "$NEO_DATA" | tail -1)
  echo "  source $((need/1024/1024/1024))G, free $((have/1024/1024/1024))G"
  T0=$(date +%s)
  # -a keeps mtimes (the restore's quick check); no --delete: never removes anything. Root opens
  # nothing: the rsync that reads runs as the old account, which could put a link to root's own
  # files here, and the one that writes as $NEO_USER. They talk over two pipes ("localhost" is
  # only a word rsync needs). What the old account cannot read is left to the cutover (code 23).
  coproc OLD_SIDE { cd / && exec setsid -w runuser -u "$OLD_USER" -- env -i PATH=/usr/local/bin:/usr/bin:/bin LANG=C.UTF-8 \
    ionice -c3 nice -n 19 rsync --server --sender --timeout=600 -slWDtpr; }
  old_pid=$OLD_SIDE_PID; rc=0
  # rsync hands its helper ends that do not wait, which cat takes for an error
  wait_on='import os; os.set_blocking(0, True); os.set_blocking(1, True)'
  # opened anew: bash closes a coproc's own two, and copies of them, in the programs it starts
  exec 3<"/dev/fd/${OLD_SIDE[0]}" 4>"/dev/fd/${OLD_SIDE[1]}"
  # no setuid or setgid bit: the old account's program would become one that runs as $NEO_USER
  ( cd / && exec setsid -w runuser -u "$NEO_USER" -- env -i PATH=/usr/local/bin:/usr/bin:/bin LANG=C.UTF-8 \
    ionice -c3 nice -n 19 rsync -aWs --no-o --no-g --chmod=Du+rwx,ug-s --timeout=600 -e "sh -c 'python3 -Ic \"$wait_on\"; exec 5<&0; cat <&5 >&4 3<&- & exec cat <&3 4>&- 5<&-'" \
    "localhost:$SRC_WS/" "$NEO_DATA/workspaces/" ) </dev/null &
  new_pid=$!
  trap 'kill "$old_pid" "$new_pid" 2>/dev/null; die "stopped; what was copied stays, run the preseed again"' INT TERM HUP
  wait "$new_pid" || rc=$?
  trap - INT TERM HUP
  exec 3<&- 4>&-; kill "$old_pid" 2>/dev/null || true
  case "$rc" in
    0) ;;
    23|24) echo "  WARN: some files could not be read as $OLD_USER, or changed meanwhile (above): the cutover copies them" ;;
    *) die "the copy of the workspaces failed (rsync code $rc)" ;;
  esac
  echo "PRESEED OK in $(( $(date +%s) - T0 ))s; run it again right before the cutover to shrink the delta"
  exit 0
fi
if [ "$MODE" = rollback ]; then
  step "rollback: stop neo-*, put the old unit files back, start the old units from the untouched old tree"
  LIST="$(ls -t "$BACKUP_DIR"/old-units-enabled-*.txt 2>/dev/null | head -1 || true)"
  [ -n "$LIST" ] || die "no old-units list in $BACKUP_DIR (was cutover run?)"
  UDIR="${LIST%.txt}"; UDIR="${UDIR/old-units-enabled-/old-unit-files-}"
  [ -d "$UDIR" ] || die "no saved old unit files at $UDIR"
  for u in $(systemctl list-units --no-legend --plain --all 'neo-*' | awk '{print $1}'); do systemctl stop "$u" 2>/dev/null || true; done
  for u in $(systemctl list-unit-files --no-legend --plain 'neo-*' | awk '{print $1}'); do systemctl disable "$u" 2>/dev/null || true; done
  # The new install wrote neo-*.service over the old files of the SAME name;
  # put every saved old file (and exactly its saved drop-ins) back.
  for f in "$UDIR"/*; do
    n="$(basename "$f")"
    case "$n" in *.d) continue ;; esac
    rm -rf "${SYSD:?}/${n:?}.d"; cp -a "$f" "$SYSD/$n"
    [ -d "$UDIR/$n.d" ] && cp -a "$UDIR/$n.d" "$SYSD/$n.d"
  done
  systemctl daemon-reload
  xargs -r systemctl enable < "$LIST"
  xargs -r systemctl start < "$LIST"
  echo "restored $(ls "$UDIR" | grep -vc '\.d$') old unit files; started $(wc -l < "$LIST")"
  for f in "$BACKUP_DIR"/nginx-*.conf.bak; do [ -e "$f" ] || continue; done
  if [ -d "$BACKUP_DIR/nginx-sites" ]; then
    rm -f /etc/nginx/sites-enabled/neo /etc/nginx/sites-enabled/neo-public   # install-path-ok
    cp -a "$BACKUP_DIR/nginx-sites/." /etc/nginx/sites-enabled/    # install-path-ok
  fi
  SPA_LINK="${NEO_CUTOVER_SPA_LINK:-/var/www/html/app}"          # install-path-ok
  SPA_OLD="$(ls -dt "$SPA_LINK".pre-cutover-* 2>/dev/null | head -1 || true)"
  if [ -L "$SPA_LINK" ] && [ -n "$SPA_OLD" ]; then rm -f "$SPA_LINK" && mv "$SPA_OLD" "$SPA_LINK" && echo "restored $SPA_LINK"; fi
  if [ -d "$BACKUP_DIR/sudoers-aside" ]; then cp -a "$BACKUP_DIR"/sudoers-aside/* /etc/sudoers.d/ && visudo -c; fi  # install-path-ok
  # what the cutover's port added for the new user goes first; then the old crontab comes back
  # (root runs the signed release, never one with local changes)
  CP="$NEO_PREFIX/vendor/neo/install/cron_port.py"
  if [ -s "$CP" ]; then python3 -I "$CP" remove --user "$NEO_USER" --data "$NEO_DATA" --prefix "$NEO_PREFIX" || echo "  WARN: cron_port remove failed"
  else crontab -u "$NEO_USER" -r 2>/dev/null || true; fi
  CRON="$(find "$BACKUP_DIR" -maxdepth 1 -name 'crontab-*.txt' -size +0 -printf '%T@ %p\n' 2>/dev/null | sort -rn | head -1 | cut -d' ' -f2- || true)"
  if [ -n "$CRON" ]; then crontab -u "$OLD_USER" "$CRON" && echo "  restored $OLD_USER's crontab from $CRON"; fi
  nginx -t && systemctl reload nginx
  sleep 5
  curl -fsS -m 10 "$HOST_ORIGIN:${OLD_WEB_PORT:-8443}/healthz" | plain && echo "ROLLBACK OK" || echo "ROLLBACK: old web not healthy yet, check journalctl -u '$OLD_UNITS'"
  exit 0
fi

[ "$MODE" = plan ] || [ "$MODE" = cutover ] || die "mode must be plan | cutover | rollback"
[ -n "$ARTIFACT" ] && [ -n "$PUBKEY" ] || die "--artifact and --pubkey are required"

# ---------------------------------------------------------------- 1. preflight
step "1. preflight ($ENV_MODE)"
own_workspaces
echo "old root=$OLD_ROOT  old user=$OLD_USER  old home=$OLD_HOME  old units=${OLD_UNITS:-discovered}"
echo "new: NEO_PREFIX=$NEO_PREFIX NEO_DATA=$NEO_DATA NEO_USER=$NEO_USER"
df -h "$(dirname "$NEO_DATA")" "$BACKUP_DIR" | sed 's/^/  /'
if [ "$NO_ARCHIVE" = 1 ]; then  # restore's copy of the old tree (+10%), no archive
  OLDTREE_KB=0
  COPY_KB=$(du -sk --exclude='.venv' --exclude='node_modules' --exclude='.git' "$OLD_ROOT" 2>/dev/null | awk '{s+=$1} END {print int(s*1.1)}')
else
  OLDTREE_KB=$(du -sk --exclude='.venv' --exclude='node_modules' "$OLD_ROOT" "$OLD_HOME" 2>/dev/null | awk '{s+=$1} END {print s+0}')
  COPY_KB=$OLDTREE_KB
fi
# A preseed already put the workspaces in place; restore only copies the delta,
# so that part of the old tree needs no free space a second time.
if [ -d "$NEO_DATA/workspaces" ] && [ -d "$OLD_ROOT/slackbot/workspaces" ]; then
  PRESEED_KB=$(du -sk "$NEO_DATA/workspaces" 2>/dev/null | awk '{print $1}')
  OLDWS_KB=$(du -sk "$OLD_ROOT/slackbot/workspaces" 2>/dev/null | awk '{print $1}')
  [ "${PRESEED_KB:-0}" -gt "${OLDWS_KB:-0}" ] && PRESEED_KB=$OLDWS_KB
  COPY_KB=$(( COPY_KB - ${PRESEED_KB:-0} * 11 / 10 ))
  [ "$COPY_KB" -ge 1048576 ] || COPY_KB=1048576
  echo "  preseeded workspaces: $((${PRESEED_KB:-0}/1024)) MB already in place (not counted again)"
fi
# install.sh refuses below 20G free, and it runs AFTER the DB snapshots, i.e.
# inside the downtime (a refusal there rolls everything back). So the
# snapshots + max(restore copy, install's 20G) must fit BEFORE anything stops.
SNAP_KB=$(find "$OLD_ROOT" -maxdepth 2 -name '*.db' -type f -not -path '*/node_modules/*' -print0 | du -skc --files0-from=- 2>/dev/null | awk '{if (last > max) max = last; last = $1} END {print last + max}')  # + one: each copy is made beside its database first
rooms "$OLDTREE_KB" "$COPY_KB" "${SNAP_KB:-0}"
# The old user's crontab is PORTED, not dropped: cron_port.py
# from the SIGNED artifact reads it and prints one verdict per job. Its jobs
# stop for the downtime window only; the port is applied once /healthz is OK.
# Nothing from the package is used before its signature is checked, and what was
# checked is what gets used: work on a copy only root can write.
PKG_DIR="$(mktemp -d)"
cp -- "$ARTIFACT" "$ARTIFACT.sig" "$PKG_DIR/" || die "cannot read $ARTIFACT and $ARTIFACT.sig"
ARTIFACT="$PKG_DIR/$(basename "$ARTIFACT")"
openssl dgst -sha256 -binary "$ARTIFACT" > "$PKG_DIR/digest"
base64 -d "$ARTIFACT.sig" > "$PKG_DIR/sig" 2>/dev/null || cp "$ARTIFACT.sig" "$PKG_DIR/sig"
openssl pkeyutl -verify -pubin -inkey "$PUBKEY" -rawin -in "$PKG_DIR/digest" -sigfile "$PKG_DIR/sig" >/dev/null 2>&1 \
  || die "the package is not signed by $PUBKEY"
CRON_PORT_DIR="$(mktemp -d)"
CRON_PORT="$CRON_PORT_DIR/cron_port.py"
for f in cron_port.py neo_restore.py neo_update.py legacy_map.py; do
  tar -xOf "$ARTIFACT" --wildcards "*/neo/install/$f" > "$CRON_PORT_DIR/$f" 2>/dev/null || true
done
# Whose folders they are can make the import refuse: ask now, not once the old box is stopped.
if [ -s "$CRON_PORT_DIR/neo_restore.py" ]; then
  python3 -I - "$CRON_PORT_DIR" "$OLD_ROOT" "$OLD_HOME" "$SOURCE_CREDS" "$NEO_DATA" "$NEO_PREFIX" "$NEO_USER" <<'PYS' 2>&1 | plain >&2 || die "the import would refuse the old box (above); nothing was stopped"
import sys
sys.path.insert(0, sys.argv[1])
import neo_restore
try:
    neo_restore.check_legacy(sys.argv[2], sys.argv[3] or None, sys.argv[4] or None, *sys.argv[5:])
except (neo_restore.RestoreError, OSError) as e:
    sys.exit("neo-setup restore: REFUSED: %s" % e)
PYS
fi
CRON_TXT="$CRON_PORT_DIR/old-crontab.txt"
crontab -u "$OLD_USER" -l > "$CRON_TXT" 2>/dev/null || : > "$CRON_TXT"
CRON_N=$(grep -cv '^[[:space:]]*\(#\|$\)' "$CRON_TXT" || true)
PORT_CRON=0
if [ "${CRON_N:-0}" -gt 0 ]; then
  if [ "$DROP_CRONTAB" = 1 ]; then
    echo "  old user's crontab: $CRON_N job(s); --drop-crontab: they will be REMOVED, not ported"
  elif [ -s "$CRON_PORT" ] && [ -s "$CRON_PORT_DIR/neo_restore.py" ]; then
    PORT_CRON=1
    echo "  old user's crontab: ported by the cutover (cron_port.py from the artifact):"
    python3 -I "$CRON_PORT" plan --crontab "$CRON_TXT" --old-root "$OLD_ROOT" --old-home "$OLD_HOME" \
        --data "$NEO_DATA" --prefix "$NEO_PREFIX" --code "$NEO_PREFIX/current" --user "$NEO_USER" \
        --etc /etc/neo --svc-home "${NEO_SVC_HOME:-$NEO_DATA/home}" || die "cron_port plan failed"
  else
    die "the old user's crontab has $CRON_N job(s) and this artifact has no neo/install/cron_port.py to port them. Use an artifact that ships it (or pass --drop-crontab to remove them)"
  fi
fi
if [ "$ENV_MODE" = prod ]; then
  PROOF="$BACKUP_DIR/cutover-staging-proof.json"
  [ -f "$PROOF" ] || die "prod needs the staging proof at $PROOF (run on staging with a copy of prod data first)"
  python3 -Ic "import json,sys; d=json.load(open(sys.argv[1])); assert d.get('ok') is True, d" "$PROOF" \
    || die "the staging proof is not ok"
fi
# Cut over already = a neo-* unit RUNNING THE RELEASE is active. Old neo-*
# units that run the old tree are expected.
for u in $(systemctl list-units --no-legend --plain --state=active 'neo-*' | awk '{print $1}'); do
  fp="$(systemctl show -P FragmentPath "$u" 2>/dev/null)"
  if [ -n "$fp" ] && grep -qF "$NEO_PREFIX" "$fp" 2>/dev/null; then
    die "$u runs $NEO_PREFIX: this box was cut over already (or half). Investigate before re-running."
  fi
done
# The old user can put a pipe where SQLite looks for a side file: root would wait for ever.
plain_sides() {
  local odd
  odd="$(find "$OLD_ROOT" -maxdepth 2 \( -name '*.db-wal' -o -name '*.db-shm' -o -name '*.db-journal' \) ! -type f 2>/dev/null || true)"
  [ -z "$odd" ] || die "not a file, but beside a database: $(printf '%s' "$odd" | plain). Move it away and run this again"
  # sqlite3 would read a quote or a line break in a name as the end of it, and what follows as another file
  odd="$(LC_ALL=C find "$OLD_ROOT" -maxdepth 2 -path "*[[:cntrl:]\"'\\\\]*" -name '*.db' 2>/dev/null || true)"
  [ -z "$odd" ] || die "a quote, a backslash or a control character in the path of a database: $(printf '%s' "$odd" | plain). Rename that file or folder and run this again"
  odd="$(find "$OLD_ROOT" -maxdepth 2 -name '*.db' -type f -not -path '*/node_modules/*' -printf '%P\n' 2>/dev/null | LC_ALL=C tr / _ | LC_ALL=C sort | LC_ALL=C uniq -d || true)"
  [ -z "$odd" ] || die "two databases would get the same copy: $(printf '%s' "$odd" | plain). Rename one of them and run this again"
}
plain_sides
# Asked now, not once the old box is stopped: can the old account read each of them?
readable_dbs() {
  local db
  find "$OLD_ROOT" -maxdepth 2 -name '*.db' -type f -not -path '*/node_modules/*' -print0 | while IFS= read -r -d '' db; do
    as_old sqlite3 -init /dev/null -cmd '.timeout 30000' "$db" 'select count(*) from sqlite_master' >/dev/null 2>&1 \
      || [ ! -e "$db" ] || die "$OLD_USER cannot read the database $(printf '%s' "$db" | plain): give it back to that account, or move it away if it is not one of Neo's; nothing was stopped"
  done
}
readable_dbs
ADMIN_EMAIL="${ADMIN_EMAIL:-$(as_old sqlite3 -safe -init /dev/null -readonly "$OLD_ROOT/slackbot/state.db" "select email from users where role in ('super_admin','owner') order by (role='owner') desc, id limit 1" 2>/dev/null | plain || true)}"
[ -n "$ADMIN_EMAIL" ] || die "no super admin in the old state.db: pass --admin-email"
echo "admin email (install.sh --admin-email; no setup link is issued once the old users are restored): $ADMIN_EMAIL"
OLD_LIST="$(old_unit_files || true)"   # once, in THIS shell: pipelines run old_list in subshells
[ -n "$OLD_LIST" ] || die "found no old units (pass --old-units)"
echo "old units ($(old_list | wc -l)): $(old_list | tr '\n' ' ')"
echo "old units active now: $(old_units_active | wc -l)"

# ---------------------------------------------------------------- 2. export (read-only)
step "2. export: consistent DB snapshots + one archive of the old box (copied, never moved)"
SNAP="$BACKUP_DIR/snap-$STAMP"; [ "$MODE" = plan ] || mkdir -p "$SNAP/db"
if [ "$MODE" = cutover ]; then
  old_units_enabled > "$BACKUP_DIR/old-units-enabled-$STAMP.txt"
  echo "old units enabled: $(wc -l < "$BACKUP_DIR/old-units-enabled-$STAMP.txt")"
  # Save every old unit file + drop-in dir BEFORE install.sh writes neo-*.service
  # over the ones that share a name: rollback restores them from here.
  UDIR="$BACKUP_DIR/old-unit-files-$STAMP"; mkdir -p "$UDIR"
  # Units that already have a neo-app-* name, for step 5: the release's are left from
  # an earlier cutover, any other is the old box's own, whatever --old-units says.
  APP_UNITS="$BACKUP_DIR/old-app-units-$STAMP"; mkdir -p "$APP_UNITS/own" "$APP_UNITS/left"
  for f in "$SYSD"/neo-app-*.service; do
    [ -f "$f" ] || continue
    # an app's -cred unit names no folder of the release: it goes with the app's
    if grep -qsF "${NEO_PREFIX%/}/" "$f" "${f%-cred.service}.service"; then cp -a "$f" "$APP_UNITS/left/"; continue; fi
    cp -a "$f" "$APP_UNITS/own/"; cp -a "$f" "$UDIR/"
    [ -d "$f.d" ] && cp -a "$f.d" "$UDIR/"; true
  done
  old_list | while read -r u; do
    cp -a "$SYSD/$u" "$UDIR/"; [ -d "$SYSD/$u.d" ] && cp -a "$SYSD/$u.d" "$UDIR/"; true
  done
  echo "saved $(ls "$UDIR" | grep -vc '\.d$') old unit files to $UDIR"
  [ "$YES" = 1 ] || { read -r -p "Stop the old units now (downtime starts)? [y/N] " a; [ "$a" = y ] || die "aborted"; }
  # timers/paths first so nothing re-triggers a service we just stopped
  # From here on the old box is DOWN: any failure rolls back automatically.
  CUTOVER_OK=0
  auto_rollback() {
    rc=$?; [ "$CUTOVER_OK" = 1 ] && return
    echo; echo "!! cutover failed (exit $rc) after the old units stopped: rolling back"
    bash "$0" rollback --old-root "$OLD_ROOT" --old-user "$OLD_USER" --backup-dir "$BACKUP_DIR" || echo "!! ROLLBACK FAILED: run it by hand: bash $0 rollback --old-root $OLD_ROOT --old-user $OLD_USER --backup-dir $BACKUP_DIR"
    exit "$rc"
  }
  trap auto_rollback EXIT
  old_list | grep -E '\.(timer|path|socket)$' | xargs -r systemctl stop || true
  old_list | grep -E '\.service$' | xargs -r systemctl stop || true
  sleep 3
  [ -z "$(old_units_active)" ] || die "old units still active: $(old_units_active | tr '\n' ' ')"
  # Retire them so a reboot cannot start the old tree beside the new one, and
  # remove the old files that sit in the neo-* namespace (saved above) so the
  # install's units are the only neo-* files and no old drop-in (e.g.
  # neo-web.service.d/50-resilience.conf) silently applies to a new unit.
  old_list | xargs -r systemctl disable 2>/dev/null || true
  old_list | { grep '^neo-' || true; } | while read -r u; do rm -rf "${SYSD:?}/${u:?}" "${SYSD:?}/${u:?}.d"; done
  systemctl daemon-reload
fi
# sqlite .backup gives a consistent copy even with a -wal; neo_restore prefers these.
plain_sides
find "$OLD_ROOT" -maxdepth 2 -name '*.db' -type f -not -path '*/node_modules/*' -print0 | while IFS= read -r -d '' db; do
  rel="${db#"$OLD_ROOT"/}"
  if [ "$MODE" = plan ]; then echo "  would snapshot $rel ($(du -h "$db" | cut -f1))" | plain; continue; fi
  # looked at again: the old account may have made another one since plain_sides
  case "$rel" in *[[:cntrl:]\"\'\\]*) die "a quote, a backslash or a control character in the path of a database: $(printf '%s' "$rel" | plain)" ;; esac
  [ ! -e "$SNAP/db/${rel//\//_}.snapshot" ] || die "two databases would get the same copy: $(printf '%s' "$rel" | plain). Rename it and run this again"
  as_old sh -ec 't="$(mktemp -d "${1%/*}/.neo-move-XXXXXX" 2>/dev/null || mktemp -d)"; trap '\''rm -rf -- "$t"'\'' EXIT
    sqlite3 -init /dev/null "$1" ".backup '\''$t/copy'\''" >&2; cat "$t/copy"' sh "$db" > "$SNAP/db/${rel//\//_}.snapshot" \
    || die "could not copy the database $(printf '%s' "$rel" | plain)"
  echo "  snapshot $rel" | plain
done
ARCHIVE="$BACKUP_DIR/old-box-$STAMP.tar.zst"
if [ "$NO_ARCHIVE" = 1 ]; then
  ARCHIVE="$SNAP"; echo "  --no-archive: old tree left in place untouched; DB snapshots in $SNAP"
elif [ "$MODE" = plan ]; then
  echo "  would archive $OLD_ROOT + $OLD_HOME (excl .venv/node_modules/.git) to $ARCHIVE"
else
tar --zstd -cpf "$ARCHIVE" \
    --exclude='.venv' --exclude='node_modules' --exclude='.git' \
    "$OLD_ROOT" "$OLD_HOME" "$SNAP" 2>/dev/null || [ $? -eq 1 ]
sha256sum "$ARCHIVE" | tee "$ARCHIVE.sha256"
fi
# keep the backup only when there is something in it: rollback restores the newest
# NON-EMPTY one, and a later plan must never shadow it with an empty file
if [ -s "$CRON_TXT" ]; then cp -p "$CRON_TXT" "$BACKUP_DIR/crontab-$STAMP.txt"; fi
if [ "$MODE" = cutover ] && [ -s "$BACKUP_DIR/crontab-$STAMP.txt" ]; then
  # the old jobs write to the OLD tree and run old code: off for the downtime window
  # (the backup above is what rollback restores; the port is applied after /healthz)
  crontab -u "$OLD_USER" -r 2>/dev/null || true
  echo "  old user's crontab saved to $BACKUP_DIR/crontab-$STAMP.txt and removed for the downtime window"
fi
[ "$MODE" = plan ] || echo "archive: $ARCHIVE ($(du -sh "$ARCHIVE" | cut -f1)) -- keep until the new box is proven"

# ---------------------------------------------------------------- 3. fresh install
step "3. fresh install from the signed release (neo user, neo-* units, NEO_HOME/NEO_DATA)"
INSTALL_SH="$(mktemp -d)/install.sh"
tar -xOf "$ARTIFACT" --wildcards '*/neo/install/install.sh' > "$INSTALL_SH" 2>/dev/null \
  || die "could not read neo/install/install.sh from $ARTIFACT"
if [ "$MODE" = cutover ]; then
  # install.sh removes sites-enabled/default and adds neo; save the exact set first.
  rm -rf "${BACKUP_DIR:?}/nginx-sites"; mkdir -p "$BACKUP_DIR/nginx-sites"
  cp -a /etc/nginx/sites-enabled/. "$BACKUP_DIR/nginx-sites/"       # install-path-ok
  ls -A /etc/nginx/sites-enabled > "$BACKUP_DIR/nginx-sites-enabled-$STAMP.txt"  # install-path-ok
fi
ENABLED_LIST="$BACKUP_DIR/old-units-enabled-$STAMP.txt"
if [ ! -f "$ENABLED_LIST" ]; then ENABLED_LIST="$(mktemp)"; old_units_enabled > "$ENABLED_LIST"; fi
WITH_GROUPS="$(opt_groups "$ENABLED_LIST")"
# an old disk cleanup may run from the crontab, not as a unit
if [ "$PORT_CRON" = 1 ] && grep -q 'disk-reaper' "$CRON_TXT"; then
  case ",$WITH_GROUPS," in *,reaper,*) ;; *) WITH_GROUPS="${WITH_GROUPS:+$WITH_GROUPS,}reaper" ;; esac
fi
echo "  optional groups the old box ran: ${WITH_GROUPS:-none}"
WITH_ARG=""; [ -z "$WITH_GROUPS" ] || WITH_ARG="--with $WITH_GROUPS"
if [ "$MODE" = plan ]; then
  echo "  would run: bash install.sh --artifact $ARTIFACT --pubkey $PUBKEY --env $ENV_MODE ${DOMAIN:+--domain $DOMAIN} --admin-email $ADMIN_EMAIL $ACCESS_ARG $SKIP_HARDEN_ARG $WITH_ARG --yes"
  [ -n "$DOMAIN" ] && echo "  NOTE: --domain makes install.sh claim :80/:443 default_server; on a box whose own nginx already serves the name, leave --domain off"
else
  if [ -e "$NEO_PREFIX/restore-not-finished.json" ]; then aside_after_rollback; fi
  NEO_DATA="$NEO_DATA" NEO_PREFIX="$NEO_PREFIX" NEO_USER="$NEO_USER" \
    bash "$INSTALL_SH" --artifact "$ARTIFACT" --pubkey "$PUBKEY" --env "$ENV_MODE" \
      ${DOMAIN:+--domain "$DOMAIN"} --admin-email "$ADMIN_EMAIL" $ACCESS_ARG $SKIP_HARDEN_ARG $WITH_ARG --yes
  systemctl stop 'neo-*' || true        # install starts them; restore refuses while they run
  # install.sh enables the voice group's tunnel too; on a rehearsal box it must
  # never re-point the shared phone number (step 7 honours the same switch)
  if [ "${NEO_CUTOVER_NO_TUNNEL:-0}" = 1 ]; then
    systemctl disable --now neo-voice-tunnel.service 2>/dev/null || true
  fi
fi

rm -f "$ARTIFACT"   # root's own copy

# ---------------------------------------------------------------- 4. import
step "4. import the old data (neo-setup restore --from-legacy)"
if [ "$MODE" = plan ]; then
  { [ -f "$NEO_PREFIX/restore-applied.json" ] || [ -f "$NEO_DATA/restore-applied.json" ]; } && echo "  NOTE: a previous cutover's restore is in $NEO_DATA; the cutover moves its DBs aside first, so a \"refuse\" below is expected"
  if [ -x /usr/local/bin/neo-setup ]; then neo_restore; else
    echo "  (no install yet: the plan will print after step 3 of a cutover; a dry run of"
    echo "   'neo-setup restore $ARCHIVE' works on any installed box, e.g. staging)"; fi
else
  aside_after_rollback
  neo_restore --apply
  # Same box, same name: keep the old public URL (links in mail, cards, Slack,
  # OAuth callbacks) and the old session secret (nobody is signed out). The
  # restore keeps the FRESH install's values for both. Values never print.
  NEW_ENV="${NEO_CUTOVER_ENV_FILE:-/etc/neo/neo.env}"
  if [ -f "$NEW_ENV" ]; then
    install -m 0600 "$NEW_ENV" "$BACKUP_DIR/neo.env.pre-carry-$STAMP"
    python3 -I - "$NEW_ENV" "$OLD_ROOT/vulcan/.env" "$OLD_ROOT/slackbot/.env" <<'PYC'
import os, sys
new, olds = sys.argv[1], sys.argv[2:]
KEYS = ("VULCAN_PUBLIC_URL", "VULCAN_SESSION_SECRET")
old = {}
for f in olds:
    if not os.path.isfile(f):
        continue
    for line in open(f):
        k, sep, v = line.rstrip("\n").partition("=")
        q = v.strip()
        # The old user wrote this. A form feed would end the line for some readers, and an open
        # quote or a last backslash would swallow the lines below: a setting of its own in neo.env.
        inner = q[1:-1] if len(q) > 1 and q[0] == q[-1] and q[0] in "'\"" else q
        if not q.isprintable() or any(c in inner for c in "'\"\\"):
            continue
        if sep and k.strip() in KEYS and q and k.strip() not in old:
            old[k.strip()] = v
lines = [x + "\n" for x in open(new).read().removesuffix("\n").split("\n")]
done = set()
for i, line in enumerate(lines):
    k = line.partition("=")[0].strip()
    if k in old:
        lines[i] = "%s=%s\n" % (k, old[k]); done.add(k)
for k in old:
    if k not in done:
        lines.append("%s=%s\n" % (k, old[k]))
st = os.stat(new)
tmp = new + ".carry"
fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
os.write(fd, "".join(lines).encode()); os.close(fd)
os.chown(tmp, st.st_uid, st.st_gid); os.chmod(tmp, st.st_mode & 0o777)
os.replace(tmp, new)
print("  carried from the old box: " + (", ".join(sorted(old)) or "nothing"))
PYC
  fi
fi

# ---------------------------------------------------------------- 5. per-app state + units
step "5. app service state (StateDirectory renamed: <old-user>-app-<slug> -> neo-app-<slug>)"
if [ "$MODE" = cutover ]; then
  # Before the copy: whose is it? The app's unit file on the old account tells
  # whether the data is its own, and not a deleted app's; else install refuses.
  # Archived apps too, because they can be brought back.
  # Started by root, so from the signed release, and it opens Neo's database as Neo.
  # app_leftovers takes root back only to look at and rename what is root's.
  # Prints the folders to copy. What it does not judge, or a deleted app's, stays
  # where it is: a claim from before could open it to someone else. Data that no
  # unit file and no claim tells of is copied, and install refuses to open it.
  THEIRS="$( cd "$NEO_PREFIX/vendor" && env NEO_DATA="$NEO_DATA" NEO_USER="$NEO_USER" \
      NEO_CUTOVER_OLD_USER="$OLD_USER" NEO_CUTOVER_UNITS="$APP_UNITS" \
      "$NEO_PREFIX/vendor/.venv/bin/python" - <<'PYDATA'
import contextlib, json, os, pwd, sqlite3, sys
me = pwd.getpwnam(os.environ["NEO_USER"])
os.setgroups(os.getgrouplist(me.pw_name, me.pw_gid))
os.setegid(me.pw_gid)
os.seteuid(me.pw_uid)
from pathlib import Path
from neo.domain import org_apps, app_service
try:
    from neo.domain.app_leftovers import claim_moved_data, set_aside_an_earlier_move
except ImportError:
    print("ALL")    # an older release, which has its own way to tell
    sys.exit(0)
units = Path(os.environ["NEO_CUTOVER_UNITS"])
set_aside_an_earlier_move(units / "left")
with contextlib.closing(org_apps._conn()) as conn:
    conn.text_factory = bytes       # one name or record that is not text stops only itself
    rows = conn.execute("SELECT slug, spec_json FROM org_apps ORDER BY slug").fetchall()
for slug, text in rows:             # not list_specs: one bad record stops it
    try:
        slug = slug.decode()
        spec = json.loads(text.decode())
        if spec["slug"] != slug:
            raise ValueError("its record names another app")
        if spec.get("kind") != "service":
            continue
        name = org_apps.service_unit_name(slug)     # refuses a name with a line break
        old = "%s-app-%s" % (os.environ["NEO_CUTOVER_OLD_USER"], slug)
        if claim_moved_data(slug, app_service.UNIT_DIR / (old + ".service"), units / "own" / name):
            print("neo-app-" + slug)
    except (ValueError, TypeError, KeyError, AttributeError, OverflowError,
            RecursionError, sqlite3.OperationalError) as e:
        if isinstance(e, sqlite3.Error) and "decode to UTF-8" not in str(e):
            raise                   # the database cannot be read: the move stops
        print("  WARN %a: cannot tell what is its data: %a" % (slug, str(e)), file=sys.stderr)
PYDATA
  )" || die "could not tell whose app data is copied"
fi
for d in "$STATE_ROOT"/"$OLD_USER"-app-* "$STATE_ROOT"/private/"$OLD_USER"-app-*; do
  [ -e "$d" ] || continue
  new="${d/\/$OLD_USER-app-/\/neo-app-}"
  echo "  $d -> $new"
  if [ "$MODE" = cutover ]; then
    [ -e "$new" ] && { echo "    exists, kept as is"; continue; }
    if ! grep -qxF -e "${new##*/}" -e ALL <<<"${THEIRS:-}"; then
      echo "    not copied: it cannot be told that this data is that app's. It stays in $d"; continue
    fi
    t="$(readlink "$d" || true)"
    case "$t" in private/*|"$STATE_ROOT"/private/*)     # systemd's own link
      ln -sfn "${t/$OLD_USER-app-/neo-app-}" "$new"; continue ;;
    esac
    cp -a "$d" "$new"                    # copy: the old one stays for rollback
  fi
done
if [ "$MODE" = cutover ]; then
  echo "  regenerating every service app's units as neo-app-*"
  # Runs as ROOT: a packaged box grants $NEO_USER no sudo for unit files
  # (the old sudo grant is moved aside in step 8), so as $NEO_USER
  # every app failed "sudo: a password is required". apps/ needs no
  # new owner before or after: the restore writes it as $NEO_USER, and so does this.
  # As root, so from the signed release; its .neo-layout still names `current`
  # as the folder the units use. It works in Neo's folders as Neo: only the
  # acting account changes, so its own `sudo` calls for the units are still root's.
  ( cd "$NEO_PREFIX/vendor" && env NEO_DATA="$NEO_DATA" NEO_USER="$NEO_USER" \
      NEO_CUTOVER_NO_APP_START="${NEO_CUTOVER_NO_APP_START:-0}" "$NEO_PREFIX/vendor/.venv/bin/python" - <<'PY2'
import contextlib, json, os, pwd
me = pwd.getpwnam(os.environ["NEO_USER"])
os.setgroups(os.getgrouplist(me.pw_name, me.pw_gid))
os.setegid(me.pw_gid)
os.seteuid(me.pw_uid)
from neo.domain import org_apps, app_service
with contextlib.closing(org_apps._conn()) as conn:
    conn.text_factory = bytes
    rows = conn.execute("SELECT slug, spec_json, archived_at FROM org_apps"
                        " WHERE org = 'default' ORDER BY slug").fetchall()
for slug, text, archived in rows:   # as above: a bad record stops only itself
    try:
        slug = slug.decode()
        spec = json.loads(text.decode())
        if spec["slug"] != slug:
            raise ValueError("its record names another app")
        if spec.get("kind") != "service" or archived:
            continue
        org_apps.service_unit_name(slug)
        if spec.get("private_network"):     # install() refuses it too; said here in plain words
            print("  WARN %s: NOT installed. Private-network apps come in the next update; "
                  "its record and data are kept" % slug)
            continue
        app_service.install(slug)
        if os.environ.get("NEO_CUTOVER_NO_APP_START") == "1":
            print("  unit neo-app-%s (installed, NOT started: NEO_CUTOVER_NO_APP_START)" % slug)
        else:
            app_service.start(slug, wait=False); print("  unit neo-app-%s" % slug)
    except Exception as e:
        print("  WARN %a: %a" % (slug, str(e)))
PY2
  ) || echo "  WARN: app unit regeneration failed; install the apps again, as root only from $NEO_PREFIX/vendor (never repeat the copy above)"
  if [ "${NEO_CUTOVER_NO_APP_START:-0}" = 1 ]; then   # install() ENABLES; a reboot would start them
    for u in $(systemctl list-unit-files --no-legend --plain "neo-app-*" | awk '{print $1}'); do systemctl disable --now -q "$u" || true; done
  fi
  for u in $(systemctl list-unit-files --no-legend --plain "${OLD_USER}-app-*" "${OLD_USER}-egr-*" "${OLD_USER}-npr-*" | awk '{print $1}'); do
    systemctl disable --now "$u" 2>/dev/null || true
  done
fi

# ---------------------------------------------------------------- 6. claude login
step "6. Claude login: copy the old service user's login to $NEO_USER (never printed)"
# plan runs before install.sh has created the user: no such user is not an error here
NEO_HOME_DIR="$({ getent passwd "$NEO_USER" || true; } | cut -d: -f6)"
[ "$MODE" != cutover ] || [ -n "$NEO_HOME_DIR" ] || die "no $NEO_USER account after the install"
if [ "$MODE" = cutover ] && [ -f "$OLD_HOME/.claude/.credentials.json" ]; then
  # Read as the old user and written as $NEO_USER: each owns its folder, so root
  # would follow a link there. Neither gets root's terminal.
  setsid -w runuser -u "$OLD_USER" -- cat "$OLD_HOME/.claude/.credentials.json" </dev/null 2>/dev/null \
    | setsid -w runuser -u "$NEO_USER" -- sh -ec 'umask 077; mkdir -p "$1"; c="$(cat)"; [ -n "$c" ]; [ -e "$1/.credentials.json" ] || printf "%s\n" "$c" > "$1/.credentials.json"' \
    sh "$NEO_HOME_DIR/.claude" >/dev/null 2>&1 || echo "  WARN: the login was not copied: sign Claude in again on the new install"
fi

# ---------------------------------------------------------------- 7. switch
step "7. start neo-* and check /healthz"
if [ "$MODE" = cutover ]; then
  # nginx: install.sh wrote neo's site; keep the old site files aside (copies) for rollback
  # The old public site keeps serving the domain(s) and proxies / to :8443,
  # which neo-web now owns. Its /app is served from $SPA_LINK: point that at
  # the new release's published SPA so `neo update` keeps it current.
  if [ -d "$SPA_LINK" ] && [ ! -L "$SPA_LINK" ] && [ -f "$NEO_DATA/www/index.html" ]; then
    mv "$SPA_LINK" "$SPA_LINK.pre-cutover-$STAMP" && ln -s "$NEO_DATA/www" "$SPA_LINK"
    echo "  $SPA_LINK -> $NEO_DATA/www (old build kept at $SPA_LINK.pre-cutover-$STAMP)"
  fi
  for f in /etc/nginx/sites-enabled/*; do                             # install-path-ok
    case "$(basename "$f")" in neo*) ;; *) grep -q "$OLD_ROOT" "$f" 2>/dev/null && rm -f "$f" && echo "  disabled old nginx site $(basename "$f")";; esac
  done
  nginx -t || { echo "nginx -t failed"; exit 4; }   # the EXIT trap rolls back
  systemctl reload nginx
  systemctl enable --now neo-web neo-sessions
  [ -f "$NEO_DATA/../neo.env" ] || true
  for u in $(cd "$NEO_PREFIX/vendor/neo/install/units/optional" && ls *.service *.timer 2>/dev/null); do
    base="${u%.*}"; ext="${u##*.}"
    [ "$base" = neo-voice-tunnel ] && continue   # handled just below (NEO_CUTOVER_NO_TUNNEL)
    oldname="$(old_counterpart "$u")"; oldbase="${oldname%.*}"
    if grep -qxF -e "$oldbase.$ext" -e "$base.$ext" "$BACKUP_DIR/old-units-enabled-$STAMP.txt"; then
      systemctl enable --now "$u" && echo "  enabled $u (old box ran $oldbase.$ext)"
    fi
  done
  # The phone line needs its tunnel even when the old box ran it as a bare
  # process (restore script) rather than a unit: without it Twilio keeps the
  # old, dead quick-tunnel host and callers hear "application error".
  # (install.sh --with voice already ENABLED it; step 3 stopped it, so start it
  # here either way: enable --now is idempotent)
  if [ "${NEO_CUTOVER_NO_TUNNEL:-0}" != 1 ] && systemctl is-enabled -q neo-voice.service 2>/dev/null; then
    systemctl enable --now neo-voice-tunnel.service && echo "  enabled neo-voice-tunnel (voice is on; tunnel re-points Twilio)"
  fi
  ok=0
  for i in $(seq 1 30); do
    if curl -fsS -m 5 "$HOST_ORIGIN:${NEO_WEB_PORT:-8443}/healthz" >/dev/null; then ok=1; break; fi
    sleep 4
  done
  if [ "$ok" != 1 ]; then
    echo "neo-web not healthy after 2 min: ROLLING BACK"
    exit 4   # the EXIT trap rolls back
  fi
  curl -fsS -m 5 "$HOST_ORIGIN:${NEO_WEB_PORT:-8443}/healthz" | plain; echo
  CUTOVER_OK=1   # healthy: later steps no longer roll back on failure
  if [ "$PORT_CRON" = 1 ]; then
    step "7b. port the old user's crontab to $NEO_USER (timers + cron lines; nothing dropped silently)"
    if python3 -I "$CRON_PORT" apply --crontab "$CRON_TXT" --old-root "$OLD_ROOT" --old-home "$OLD_HOME" \
         --data "$NEO_DATA" --prefix "$NEO_PREFIX" --code "$NEO_PREFIX/current" --user "$NEO_USER" \
         --etc /etc/neo --svc-home "${NEO_SVC_HOME:-$NEO_DATA/home}"; then
      echo "  crontab for $NEO_USER:"; crontab -u "$NEO_USER" -l | plain | cut -c1-150 | sed 's/^/    /'
    else
      echo "!! PORTING THE CRONTAB FAILED. neo is healthy; the old jobs are NOT running. Old crontab: $BACKUP_DIR/crontab-$STAMP.txt"
      echo "!! fix and rerun: python3 -I $CRON_PORT apply --crontab $BACKUP_DIR/crontab-$STAMP.txt ... (or: sudo bash $0 rollback ...)"
      PORT_FAILED=1
    fi
  fi
fi

# ---------------------------------------------------------------- 8. sudoers
step "8. scoped sudo: old grants aside"
if [ "$MODE" = cutover ]; then
  mkdir -p "$BACKUP_DIR/sudoers-aside"
  for f in /etc/sudoers.d/"$OLD_USER"*; do                            # install-path-ok
    [ -e "$f" ] || continue
    cp -a "$f" "$BACKUP_DIR/sudoers-aside/" && rm -f "$f" && echo "  aside: $(basename "$f")"
  done
  visudo -c
fi

# ---------------------------------------------------------------- 9. proof
step "9. result"
if [ "$MODE" = cutover ]; then
  python3 -I - "$ARCHIVE" "$ENV_MODE" "$NEO_DATA" <<'PY'
import json, sys, hashlib, time, os
arc, env, data = sys.argv[1:4]
h = None
if os.path.isfile(arc):
    d = hashlib.sha256()
    with open(arc, "rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            d.update(chunk)
    h = d.hexdigest()
rec = {"ok": True, "env": env, "archive_sha256": h, "at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())}
if env == "staging":
    p = os.path.join(data, "cutover-staging-proof.json")
    if os.path.lexists(p):
        os.unlink(p)
    json.dump(rec, open(p, "x"), indent=1); print("staging proof:", p)
print(json.dumps(rec))
PY
  echo
  echo "DONE. Smoke before you call it (staging AND prod):"
  echo "  1. sign in on the web app; open an old task; its messages + attachments show"
  echo "  2. send a web turn; it answers (neo-sessions)"
  echo "  3. Slack DM the bot (if neo-slack enabled); email the inbox (if neo-email-* enabled)"
  echo "  4. one service app opens on its own subdomain (neo-app-<slug> active)"
  echo "  5. a paired Mac shows online in Devices; call the voice number and hear the agent (neo-voice-tunnel re-pointed Twilio; journalctl -u neo-voice-tunnel)"
  echo "  6. python3 tools/tree_drift.py is not relevant any more: neo runs a release, not a checkout"
  [ "$PORT_FAILED" = 0 ] || { echo "!! the crontab port FAILED (see step 7b): neo is up, its cron jobs are not"; exit 6; }
  echo "Rollback any time in the window: sudo bash $0 rollback --old-root $OLD_ROOT --old-user $OLD_USER --backup-dir $BACKUP_DIR"
  echo "After 14 quiet days: usermod -L -s /usr/sbin/nologin $OLD_USER  (userdel later, never -r)"
else
  echo "PLAN ONLY. Nothing changed. Archive for staging: $ARCHIVE"
fi
