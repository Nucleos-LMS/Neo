#!/usr/bin/env bash
# Neo installer — one command on a fresh Ubuntu 24.04 box. Idempotent.
#
#   sudo bash install.sh --artifact <path|url> --pubkey <publisher.pub> \
#        [--admin-email <email>] [--feed <url> --invite <code>] [--domain <host>]
#        [--access auto|private|tailscale] [--admin <email>] [--public-base <url>]
#        [--env staging|prod] [--turn-pool N] [--skip-hardening] [--yes]
#        [--allow-shared-account]  (turns may run as the service: NOT safe)
#        [--admin-name <name>] [--org-name <name>] [--org-kind organization|personal]
#        [--timezone <Area/City>] [--with slack,email,voice,...]
#        [--prefix <dir>] [--data <dir>] [--etc <dir>] [--web-root <dir>]
#        [--user <name>] [--apps-user <name>]
#
# Where it goes (flag > environment variable > default):
#   --prefix   NEO_PREFIX    (default below) releases/<ver>, current, venvs/, bin/
#              NEO_HOME      <prefix>/current  the code the units run
#   --data     NEO_DATA      (default below) DBs, workspaces, credentials, www/
#   --etc      NEO_ETC       (default below) neo.env, publisher.pub
#   --web-root NEO_WEB_ROOT  <data>/www    the published SPA nginx serves
#   --user     NEO_USER      neo           the service account
#   --apps-user NEO_APPS_USER neo-apps     app scripts run as this
#              NEO_TURN_USER_PREFIX neo-turn-, NEO_TURN_GROUP neo-turns (turn pool)
#
# Optional units (--with a,b or NEO_OPTIONAL_UNITS="a b"; installed + enabled
# only when named; a re-run never disables one already installed):
#   slack     neo-slack                       Slack channel (always installed;
#                                             waits until its keys are saved)
#   email     neo-email-poll.timer, neo-email-send, neo-email-watchdog
#   voice     neo-voice (+ its own venv), neo-voice-tunnel
#   triage    neo-triage.timer                hourly inbox triage
#   monitor   neo-monitor.timer               anti-pattern monitor
#   readai    neo-readai-sync.timer           Read.AI meeting cache
#   usage     neo-usage-report                weekly usage report
#   github    neo-github-token.timer          GitHub App token refresh
#   reaper    neo-disk-reaper                 disk retention (every 4h; replaces the old crontab sudo line)
#   standby   neo-web-standby                 zero-downtime promotions (never enabled)
#   all       every one of the above
#
# It asks ONE question, your email address (skipped when --admin-email is
# given or the instance is already set up), then runs unattended and ends by
# EMAILING that address the one-time setup link. The link is never printed:
# the terminal says "Check <email> to finish setup. You'll need this code:
# K7QM-4MX". The code is the other half (it is never emailed or logged; a
# lost one: sudo neo-setup code). Everything else (name,
# organization, instance name, time zone, password, Claude) is asked by the
# web setup page that link opens. The other flags only prefill that page.
#
# How people reach the box is detected, not asked (neo/install/access.sh):
#   direct   a public IPv4 (or --domain) AND Let's Encrypt can reach port 80 by
#            that name: https://<ip-dashed>.sslip.io (or the --domain), ports
#            80/443 opened, HSTS, that name only. The email carries the link.
#   private  anything else (NAT, no public IP, certificate failed, or
#            --access private): loopback only, no port opened. The email
#            carries Tailscale / SSH tunnel / --domain instructions and the link.
#
# What it does, in order (each step is safe to re-run):
#   1. preflight   Ubuntu 24.04, >=2 cpu, >=4G ram (3.5G usable), >=20G free disk
#   2. packages    python3 venv/dev, python3-cryptography, nginx, sqlite3, acl,
#                  zstd, ufw, nftables, unattended-upgrades (+ tailscale package if asked;
#                  `tailscale up` is ALWAYS a human step)
#   3. users       service user `neo` + the per-turn sandbox pool
#   4. hardening   ufw (SSH only; one that is on is left alone), sshd key-only if keys exist, unattended-upgrades
#   5. layout      NEO_PREFIX (code, root-owned) NEO_DATA (data) NEO_ETC (config)
#   6. trust       pin publisher.pub; verify the artifact BEFORE anything runs from it
#   7. access      direct (certificate + public nginx for one name) or private
#   8. env         NEO_ETC/neo.env with fresh random secrets, no org values;
#                  existing keys are never rewritten (except the public address
#                  when a direct install gets a new one)
#   9. install     the release's own neo_update.py --first-install (unpack, venvs,
#                  snapshot, flip, start, /healthz); units rendered from
#                  their templates + nginx on loopback
#  10. first admin once healthy, `neo-setup send` mails the one-time setup link
#                  (24h, single use) to the pinned address; --admin is the
#                  dev-login path and still prints its link
set -euo pipefail
# bootstrap.sh runs this with umask 077. The release, its venvs and the units are
# read by other accounts; what must stay private sets its own mode below.
umask 022
unset SVC_STDIN   # only this script says who gets input

NEO_PREFIX="${NEO_PREFIX:-/opt/neo}"   # install-path-ok: the installer's documented default, overridable
NEO_DATA="${NEO_DATA:-/var/lib/neo}"   # install-path-ok: the installer's documented default, overridable
NEO_ETC="${NEO_ETC:-/etc/neo}"         # install-path-ok: the installer's documented default, overridable
NEO_HOME="${NEO_HOME:-}"
NEO_WEB_ROOT="${NEO_WEB_ROOT:-}"
SVC="${NEO_USER:-neo}"
APP_USER="${NEO_APPS_USER:-neo-apps}"   # app scripts run as this, never as $SVC
TURN_PREFIX="${NEO_TURN_USER_PREFIX:-neo-turn-}"
TURN_GROUP="${NEO_TURN_GROUP:-neo-turns}"
OPTIONAL="${NEO_OPTIONAL_UNITS:-}"
ARTIFACT="" PUBKEY="" FEED="" INVITE="" ADMIN="" BASE="http://127.0.0.1"
ENV_MODE=staging TURN_POOL=16 TAILSCALE=0 HARDEN=1 FORCE_OS=0 SHARED_OK=0
ADMIN_EMAIL="" ADMIN_NAME="" ORG_NAME="" ORG_KIND="" ACCESS="" DOMAIN="" TZ_NAME="" ASSUME_YES=0

log() { printf '\033[1m[neo-install]\033[0m %s\n' "$*"; }
die() { printf '[neo-install] ERROR: %s\n' "$*" >&2; exit 1; }
# The release root may run code from: the signed one, never `current`, which can
# carry local changes that Neo's own user wrote. A server without the `vendor`
# link gets the signed release `current` was built from, or nothing.
signed_release() {
  local rel="$NEO_PREFIX/vendor"
  if [ ! -d "$rel" ]; then
    rel="$(readlink -f "$NEO_HOME" 2>/dev/null)" || return 1
    rel="${rel%%+local.*}"
  fi
  [ -d "$rel" ] || { log "no signed release found under $NEO_PREFIX" >&2; return 1; }
  printf '%s\n' "$rel"
}
# Text Neo's account may have written, without the control characters that steer a
# terminal. What is not UTF-8 goes first: taking out a NUL could join two halves of one.
plain() {
  tr -d '\000' | { iconv -f UTF-8 -t UTF-8 -c 2>/dev/null || true; } \
    | LC_ALL=C sed $'s/\xc2[\x80-\x9f]/?/g; s/[\x01-\x08\x0b-\x1f\x7f]/?/g'
}
# As the service user, in a session of its own: it cannot type into root's
# terminal. Nor does it get that terminal, not even to print to: whoever holds it
# open can also read what is typed there later. What it prints goes to two files
# (a pipe would keep root waiting for whatever the step leaves behind) and is shown
# when it ends: the first megabyte, without the control characters that steer a
# terminal. No input either, unless the caller sets SVC_STDIN=1: under
# `curl | bash` that input is the rest of this script. A step that hangs is ended.
as_svc() {
  (
    trap '' INT      # a Ctrl-C must not end the step half done
    [ -n "${SVC_STDIN:-}" ] || exec </dev/null
    o="$(mktemp)" && e="$(mktemp)" || exit 1
    exec 4>"$o" 5<"$o" 6>"$e" 7<"$e"
    rm -f "$o" "$e"
    rc=0
    setsid -w timeout -k 10 600 runuser -u "$SVC" -- "$@" >&4 2>&6 4>&- 5<&- 6>&- 7<&- || rc=$?
    head -c 1000000 <&5 | plain
    head -c 1000000 <&7 | plain >&2
    exit "$rc"
  )
}
trap 'exit 130' INT  # Ctrl-C no longer reaches those steps, so stop after them

while [ $# -gt 0 ]; do
  case "$1" in
    --artifact) ARTIFACT="$2"; shift 2 ;;
    --pubkey) PUBKEY="$2"; shift 2 ;;
    --feed) FEED="$2"; shift 2 ;;
    --invite) INVITE="$2"; shift 2 ;;
    --admin) ADMIN="$(printf '%s' "$2" | tr 'A-Z' 'a-z')"; shift 2 ;;
    --public-base) BASE="${2%/}"; shift 2 ;;
    --env) ENV_MODE="$2"; shift 2 ;;
    --turn-pool) TURN_POOL="$2"; shift 2 ;;
    --allow-shared-account) SHARED_OK=1; shift ;;
    --tailscale) TAILSCALE=1; shift ;;
    --skip-hardening) HARDEN=0; shift ;;
    --force-os) FORCE_OS=1; shift ;;
    --admin-email) ADMIN_EMAIL="$(printf '%s' "$2" | tr 'A-Z' 'a-z')"; shift 2 ;;
    --admin-name) ADMIN_NAME="$2"; shift 2 ;;
    --org-name) ORG_NAME="$2"; shift 2 ;;
    --org-kind) ORG_KIND="$2"; shift 2 ;;
    --access) ACCESS="$2"; shift 2 ;;
    --domain) DOMAIN="${2#https://}"; DOMAIN="${DOMAIN%%/*}"; DOMAIN="$(printf '%s' "$DOMAIN" | tr 'A-Z' 'a-z')"; shift 2 ;;
    --timezone) TZ_NAME="$2"; shift 2 ;;
    --with) OPTIONAL="$OPTIONAL ${2//,/ }"; shift 2 ;;
    --prefix) NEO_PREFIX="${2%/}"; shift 2 ;;
    --home) NEO_HOME="${2%/}"; shift 2 ;;
    --data) NEO_DATA="${2%/}"; shift 2 ;;
    --etc) NEO_ETC="${2%/}"; shift 2 ;;
    --web-root) NEO_WEB_ROOT="${2%/}"; shift 2 ;;
    --user) SVC="$2"; shift 2 ;;
    --apps-user) APP_USER="$2"; shift 2 ;;
    -y|--yes) ASSUME_YES=1; shift ;;
    -h|--help) sed -n '2,/^set -euo pipefail/p' "$0" | sed '$d'; exit 0 ;;
    *) die "unknown argument: $1" ;;
  esac
done
[ "$(id -u)" = 0 ] || die "run as root"
# The updater flips <prefix>/current between releases, so NEO_HOME is always
# that link: --home names it directly (its parent becomes the prefix).
if [ -n "$NEO_HOME" ]; then
  [ "$(basename "$NEO_HOME")" = current ] || die "--home/NEO_HOME must end in /current (the updater flips it)"
  NEO_PREFIX="$(dirname "$NEO_HOME")"
fi
NEO_HOME="$NEO_PREFIX/current"
NEO_WEB_ROOT="${NEO_WEB_ROOT:-$NEO_DATA/www}"
# Root (certbot) writes here, so it is not in $NEO_DATA, which the service user owns.
NEO_ACME_ROOT="${NEO_ACME_ROOT:-$NEO_PREFIX/acme}"
for d in "$NEO_PREFIX" "$NEO_DATA" "$NEO_ETC" "$NEO_WEB_ROOT"; do
  case "$d" in /*) ;; *) die "install directories must be absolute paths (got $d)" ;; esac
done
export NEO_PREFIX NEO_HOME NEO_DATA NEO_ETC NEO_WEB_ROOT NEO_ACME_ROOT
# Optional unit groups -> unit files under units/optional/ (see the header).
# Normalised to a space-separated list of group names; "all" expands.
ALL_OPTIONAL="slack email voice triage monitor readai usage github reaper standby"
optional_units() {  # group -> unit files
  case "$1" in
    slack)   echo "neo-slack.service" ;;
    email)   echo "neo-email-poll.service neo-email-poll.timer neo-email-send.service neo-email-watchdog.service" ;;
    voice)   echo "neo-voice.service neo-voice-tunnel.service" ;;
    triage)  echo "neo-triage.service neo-triage.timer" ;;
    monitor) echo "neo-monitor.service neo-monitor.timer" ;;
    readai)  echo "neo-readai-sync.service neo-readai-sync.timer" ;;
    usage)   echo "neo-usage-report.service" ;;
    github)  echo "neo-github-token.service neo-github-token.timer" ;;
    reaper)  echo "neo-disk-reaper.service neo-disk-reaper.timer" ;;
    standby) echo "neo-web-standby.service" ;;
    *) return 1 ;;
  esac
}
_opt=""
for g in $OPTIONAL; do
  [ "$g" = all ] && { _opt="$ALL_OPTIONAL"; break; }
  optional_units "$g" >/dev/null || die "--with: unknown optional unit group '$g' (one of: $ALL_OPTIONAL all)"
  case " $_opt " in *" $g "*) ;; *) _opt="$_opt $g" ;; esac
done
# Slack always: the unit costs nothing to set up and waits, idle, until an
# admin saves the Slack keys on the setup screen. Without it that screen would
# end in "now ask someone with a terminal".
case " $_opt " in *" slack "*) ;; *) _opt="slack $_opt" ;; esac
OPTIONAL="$(echo $_opt)"
[ -n "$ARTIFACT" ] || die "--artifact is required"
[ -n "$PUBKEY" ] || [ -f "$NEO_ETC/publisher.pub" ] || die "--pubkey is required on first install"
case "$ENV_MODE" in staging|prod) ;; *) die "--env must be staging or prod" ;; esac
[ -z "$INVITE" ] || [ -n "$FEED" ] || die "--invite needs --feed"
case "$ORG_KIND" in ""|organization|personal) ;; *) die "--org-kind must be organization or personal" ;; esac
# auto (default): direct when reachable, else private. domain/later are the
# old spellings of auto-with---domain and private.
case "$ACCESS" in ""|auto) ACCESS=auto ;; domain) ACCESS=auto; [ -n "$DOMAIN" ] || die "--access domain needs --domain <host>" ;;
  private|later) ACCESS=private ;; tailscale) ;; *) die "--access must be auto, private or tailscale" ;; esac
[ -z "$DOMAIN" ] || [[ "$DOMAIN" =~ ^([a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z]{2,63}$ ]] \
  || die "--domain must be a host name (e.g. neo.example.org), not an IP address or URL"
EMAIL_RE='^[a-z0-9._%+-]+@[a-z0-9]([a-z0-9.-]*[a-z0-9])?\.[a-z]{2,63}$'
[ -z "$ADMIN_EMAIL" ] || [[ "$ADMIN_EMAIL" =~ $EMAIL_RE ]] || die "--admin-email is not an email address"

# ---------------------------------------------------------------- 0 email
# The ONE question, asked before the long steps so the rest runs unattended.
# Only on a first install (no admin yet) and never on the --admin
# dev-login path. Read from /dev/tty so `curl ... | sudo bash` works. A re-run
# before setup finished reuses the address pinned the first time.
ask() {  # ask VAR "question" [default]
  local __v="$1" q="$2" def="${3:-}" a
  if [ -n "$def" ]; then printf '  %s [%s]: ' "$q" "$def" >/dev/tty; else printf '  %s: ' "$q" >/dev/tty; fi
  IFS= read -r a </dev/tty || a=""
  a="${a#"${a%%[![:space:]]*}"}"; a="${a%"${a##*[![:space:]]}"}"
  printf -v "$__v" '%s' "${a:-$def}"
}
has_tty() { (exec </dev/tty) 2>/dev/null; }
# Sets ADMINS. A database that cannot be read is not one without an administrator:
# going on would mail a new setup link. Called as a plain command, so `die` ends the run.
count_admins() {
  local db="$NEO_DATA/state.db" err said
  ADMINS=0
  [ -f "$db" ] && command -v sqlite3 >/dev/null 2>&1 || return 0
  err="$(mktemp)" || die "cannot read the users in $db: no temporary file"
  # rw: after a power cut SQLite may first have to put the file in order. It makes no new one.
  ADMINS="$(as_svc sqlite3 -init /dev/null -cmd '.timeout 15000' "file:$db?mode=rw" "SELECT COUNT(*) FROM users WHERE role IN ('super_admin','owner')" 2>"$err")" \
    || ADMINS="failed"
  said="$(cat "$err")"; rm -f "$err"
  if [ "$ADMINS" = failed ] && [[ "$said" == *"no such table"* ]]; then ADMINS=0; fi
  [[ "$ADMINS" =~ ^[0-9]+$ ]] || die "cannot read the users in $db: ${said:-$ADMINS}"
}
pinned_email() {  # the address an earlier run pinned, if setup is still open
  # as the service user: it can swap this name for a link to a file only root may read
  as_svc test -f "$NEO_DATA/setup-prefill.json" || return 0
  as_svc python3 -I -c 'import json,sys
try: e = json.load(open(sys.argv[1])).get("admin_email") or ""
except Exception: e = ""
print(e.strip().lower() if isinstance(e, str) else "")' "$NEO_DATA/setup-prefill.json" 2>/dev/null || true
}
step_email() {
  [ -z "$ADMIN" ] || return 0
  count_admins
  [ "$ADMINS" = 0 ] || return 0
  local pinned; pinned="$(pinned_email)"
  # The service user can write that file, and this ends up in neo.env.
  [[ "$pinned" =~ $EMAIL_RE ]] || pinned=""
  if [ -n "$pinned" ] && [ -n "$ADMIN_EMAIL" ] && [ "$pinned" != "$ADMIN_EMAIL" ]; then
    die "this install is pinned to a different admin email; finish setup from that address (sudo neo-setup resend)"
  fi
  [ -n "$ADMIN_EMAIL" ] || ADMIN_EMAIL="$pinned"
  if [ -z "$ADMIN_EMAIL" ]; then
    { [ "$ASSUME_YES" != 1 ] && has_tty; } || die "no email address: pass --admin-email you@example.org"
    printf '\n\033[1mNeo\033[0m\n' >/dev/tty
    while :; do
      ask ADMIN_EMAIL "Your email address"
      ADMIN_EMAIL="$(printf '%s' "$ADMIN_EMAIL" | tr 'A-Z' 'a-z')"
      [[ "$ADMIN_EMAIL" =~ $EMAIL_RE ]] && break
      printf '    that is not an email address\n' >/dev/tty; ADMIN_EMAIL=""
    done
  fi
  log "admin email: $ADMIN_EMAIL (the setup link goes there, nowhere else)"
}

# Tailscale: brings the box onto the admin's tailnet (prints a sign-in link
# and waits for it), then serves the loopback web port on the tailnet only.
# The tailnet name becomes the public address. Non-interactive: package only.
step_tailscale() {
  [ "$ACCESS" = tailscale ] || return 0
  if ! tailscale status >/dev/null 2>&1; then
    if [ "$ASSUME_YES" = 1 ] || ! has_tty; then
      log "tailscale installed; run 'tailscale up' yourself, then re-run this installer"
      return 0
    fi
    log "tailscale: open the sign-in link below to add this server to your tailnet"
    tailscale up </dev/tty || die "tailscale up failed"
  fi
  tailscale serve --bg http://127.0.0.1:80 >/dev/null || log "  tailscale serve failed; run: tailscale serve --bg http://127.0.0.1:80"
  local host
  host="$(tailscale status --json 2>/dev/null | jq -r '.Self.DNSName // empty' | sed 's/\.$//')"
  [ -z "$host" ] || BASE="https://$host"
  log "  reachable on your tailnet at ${BASE}"
}

step_email
[ "$ACCESS" != tailscale ] || TAILSCALE=1
ACCESS_KIND=private

# ---------------------------------------------------------------- 1 preflight
step_preflight() {
  log "preflight"
  . /etc/os-release
  if [ "${ID:-}" != ubuntu ] || [ "${VERSION_ID:-}" != "24.04" ]; then
    [ "$FORCE_OS" = 1 ] || die "Ubuntu 24.04 required (found ${PRETTY_NAME:-unknown}); --force-os to override"
  fi
  # The updater refuses this too; here nothing has been changed yet.
  [ ! -e "$NEO_PREFIX/restore-not-finished.json" ] \
    || die "a restore of Neo's data was cut off, so the data is only partly there. Run the same restore command again until it finishes (it is in $NEO_PREFIX/restore-not-finished.json), then run this again"
  local cpu ram_mb disk_gb
  cpu="$(nproc)"
  ram_mb="$(awk '/MemTotal/{print int($2/1024)}' /proc/meminfo)"
  # free space where code+data live (/opt, /var/lib are on / on a stock droplet)
  disk_gb="$(df -BG --output=avail / | tail -1 | tr -dc 0-9)"
  log "  cpu=$cpu ram=${ram_mb}MiB free_disk=${disk_gb}G"
  [ "$cpu" -ge 2 ] || die "need >=2 CPUs (found $cpu)"
  # "4G" boxes report ~3.8GiB after kernel reservations.
  [ "$ram_mb" -ge 3500 ] || die "need >=4G RAM (found ${ram_mb}MiB)"
  [ "$disk_gb" -ge 20 ] || die "need >=20G free disk (found ${disk_gb}G)"
}

# ---------------------------------------------------------------- 2 packages
# Run a command that calls apt-get, in two parts. First it only downloads, with a
# time limit: a slow package server once left an install at one silent line for
# 20 minutes. Then it installs from what was downloaded, with no network and no
# limit, because stopping dpkg half way leaves a broken package system.
# Returns 0, 124 (the download took too long) or the command's own error. What it
# printed last is in APT_SAID.
# Use: apt_in_two_parts <seconds for the download> <command...>
apt_in_two_parts() {
  local limit="$1" d part pid secs rc=0; shift
  APT_SAID=""
  d="$(mktemp -d)"
  printf '%s\n' 'APT::Get::Download-Only "true";' 'Acquire::Retries "3";' 'DPkg::Lock::Timeout "300";' > "$d/download"
  printf '%s\n' 'APT::Get::Download "false";' 'DPkg::Lock::Timeout "300";' > "$d/install"
  for part in download install; do
    [ "$part" = download ] || limit=0  # 0 = no limit
    APT_CONFIG="$d/$part" timeout -k 30 "$limit" "$@" </dev/null >"$d/out" 2>&1 &
    pid=$!
    # A Ctrl-C must end apt too, or it keeps the package lock.
    trap 'kill "$pid" 2>/dev/null || true; wait "$pid" || true; exit 130' INT
    secs=0
    while kill -0 "$pid" 2>/dev/null; do
      sleep 1; secs=$((secs + 1))
      [ $((secs % ${APT_SAY_SECS:-30})) != 0 ] \
        || log "  still at the $part, ${secs}s: $(tail -n 1 "$d/out" | tr -cd '[:print:]' | cut -c1-100)"
    done
    wait "$pid" || rc=$?
    trap 'exit 130' INT
    [ "$part/$rc" != download/137 ] || rc=124  # it had to be killed
    [ "$rc" = 0 ] || break
  done
  APT_SAID="$(tail -n 5 "$d/out")"
  rm -rf "${d:?}"
  return "$rc"
}

step_packages() {
  log "packages"
  export DEBIAN_FRONTEND=noninteractive
  local pkgs=(python3 python3-venv python3-pip python3-dev python3-cryptography build-essential
              git nginx sqlite3 acl curl jq rsync xz-utils zstd openssl ufw nftables unattended-upgrades)
  local missing=() p
  for p in "${pkgs[@]}"; do dpkg -s "$p" >/dev/null 2>&1 || missing+=("$p"); done
  if [ ${#missing[@]} -gt 0 ]; then
    log "  downloading and installing ${#missing[@]} system packages; this can take several minutes"
    local rc=0
    apt_in_two_parts "${APT_FETCH_SECS:-1800}" \
      bash -c 'apt-get update && apt-get install -y "$@"' packages "${missing[@]}" || rc=$?
    if [ "$rc" != 0 ]; then
      printf '%s\n' "$APT_SAID" | sed 's/^/  /' >&2
      [ "$rc" != 124 ] || die "the system packages did not download in time: this server's package mirror is very slow or not answering. Run the installer again"
      die "the system packages could not be installed (see the lines above)"
    fi
  fi
  # nginx's package enables a 0.0.0.0:80 default site; ours replaces it.
  rm -f /etc/nginx/sites-enabled/default
  if [ "$TAILSCALE" = 1 ] && ! command -v tailscale >/dev/null; then
    log "  tailscale package (NOT running 'tailscale up' — that is a human step)"
    curl -fsSL https://pkgs.tailscale.com/stable/ubuntu/noble.noarmor.gpg \
      -o /usr/share/keyrings/tailscale-archive-keyring.gpg
    curl -fsSL https://pkgs.tailscale.com/stable/ubuntu/noble.tailscale-keyring.list \
      -o /etc/apt/sources.list.d/tailscale.list
    apt-get update -qq && apt-get install -y -qq tailscale >/dev/null
  fi
}

# ---------------------------------------------------------------- 3 users
step_user() {
  log "service user $SVC"
  if ! id "$SVC" >/dev/null 2>&1; then
    useradd --system --home-dir "$NEO_DATA/home" --no-create-home --shell /bin/bash \
            --comment "Neo service" "$SVC"
  fi
  # App scripts NEVER run as $SVC: $SVC can read neo.env and
  # its session secret. app_runner refuses every run until this user exists.
  log "app sandbox user $APP_USER"
  if ! id "$APP_USER" >/dev/null 2>&1; then
    useradd --system --no-create-home --shell /usr/sbin/nologin \
            --comment "Neo app sandbox" "$APP_USER"
  fi
}

step_turn_pool() {
  # Every turn runs under an account of its own, a super admin's too: without the
  # neo-turn-NN pool a turn runs as $SVC and can read state.db, neo.env, every key
  # that sends and every workspace. No pool, no install, unless whoever installs
  # says --allow-shared-account. TURN_POOL_OK decides the keys.
  # The script runs as root, so it comes from the signed release. NEO_HOME stays
  # `current`: that is the path the turn wrapper is called by.
  local prov TURN_POOL_OK=0
  prov="$(signed_release)/tools/turn_users_provision.sh" || true
  if [ "$TURN_POOL" -le 0 ]; then
    log "turn pool: skipped (--turn-pool 0)"
  elif [ ! -f "$prov" ]; then
    log "turn pool: release has no turn_users_provision.sh; skipped"
  else
    log "turn pool ($TURN_POOL sandbox accounts)"
    if NEO_HOME="$NEO_HOME" NEO_DATA="$NEO_DATA" NEO_USER="$SVC" \
        NEO_TURN_USER_PREFIX="$TURN_PREFIX" NEO_TURN_GROUP="$TURN_GROUP" \
        bash "$prov" "$TURN_POOL" | sed 's/^/  /'; then
      TURN_POOL_OK=1
    fi
  fi
  if [ "$TURN_POOL_OK" = 1 ]; then
    env_default VULCAN_MULTI_USER 1
    env_default NEO_TURN_USERS 1     # forced: refuse turns if the pool goes missing
  else
    [ "$SHARED_OK" = 1 ] || die "the accounts Neo runs turns under could not be made. Without them a mail Neo reads could use every key on this server, so the install stops here. Fix what is said above and run it again. To go on anyway, for one person who accepts that: --allow-shared-account"
    log "WARNING: turns share Neo's own account (--allow-shared-account): whatever takes over a turn can read every key and send as you. This box stays single-user"
    env_default NEO_ALLOW_SHARED_ACCOUNT 1
    env_default VULCAN_MULTI_USER 0
    env_default NEO_TURN_USERS 0
  fi
}

# step_install starts Neo before step_turn_pool has decided VULCAN_MULTI_USER, and a
# running service never re-reads neo.env. Without this a fresh install runs with
# multi-user OFF (no separation between people's threads) until its first restart.
# Only a service that runs with something else is restarted: running the installer
# again on a working server interrupts nobody.
step_settings_in_use() {
  local u pid key want old=0 i
  for u in neo-web.service neo-sessions.service; do
    pid="$(systemctl show -p MainPID --value "$u" 2>/dev/null || true)"
    [ "${pid:-0}" -gt 0 ] || continue
    for key in VULCAN_MULTI_USER NEO_TURN_USERS; do
      want="$(grep -m1 "^$key=" "$NEO_ETC/neo.env" || true)"
      [ -n "$want" ] || continue
      # not grep -q: it stops early and pipefail would call that "not there"
      if ! tr '\0' '\n' < "/proc/$pid/environ" | grep -xF -- "$want" >/dev/null; then
        log "restarting $u so it uses the settings just written"
        systemctl restart "$u"
        old=1
        break
      fi
    done
  done
  [ "$old" = 1 ] || return 0
  for i in $(seq 1 60); do
    curl -fsS -m 3 http://127.0.0.1:8443/healthz >/dev/null 2>&1 && return 0
    sleep 1
  done
  die "Neo did not come back after a restart. Look at: journalctl -u neo-web -n 50"
}

# Root-owned settings that keep the send guards on in every Claude on this server,
# whatever the settings in a turn's own folder say. Never over an admin's own file.
step_managed_settings() {
  local rel d
  log "send guards for every Claude on this server"
  rel="$(signed_release)" || rel=/nonexistent
  d="$(mktemp -d)"
  if cp "$rel/tools/managed_settings_install.py" "$d/" \
      && python3 -I "$d/managed_settings_install.py" --code-dir "$NEO_HOME" | sed 's/^/  /'; then :
  else
    log "WARNING: the root-owned Claude settings were not installed. Neo still hands the guards to every Claude it starts"
  fi
  rm -rf "$d"
}

# Turns may reach the internet but not this server's inner networks, its other ports
# or the cloud's metadata address. A firewall table of its own, for those accounts only.
step_turn_firewall() {
  local rel d
  if [ "$TURN_POOL" -le 0 ]; then
    log "WARNING: turn firewall skipped (--turn-pool 0): a turn can reach this server's inner network and the cloud's metadata address"
    return
  fi
  log "turn firewall (keeps turns off this server's inner networks)"
  rel="$(signed_release)" || rel=/nonexistent
  d="$(mktemp -d)"
  if cp "$rel/tools/turn_firewall.py" "$d/" \
      && python3 -I "$d/turn_firewall.py" install --env-file "$NEO_ETC/neo.env" \
           --group "$TURN_GROUP" --service-user "$SVC" 2>&1 | sed 's/^/  /'; then :
  else
    log "WARNING: the turn firewall is NOT fully set up, for the reason above. Until it is, a turn can reach this server's inner network and the cloud's metadata address. Settings > Updates shows the state"
  fi
  rm -rf "$d"
}

# neo-web is not root, so stored apps need the root-owned sandbox launcher.
# Never fatal: without it an app run is refused and says what to install.
# From the signed release, not `current`; the installer only runs from a private
# copy.
step_app_launcher() {
  local rel src d sum ok=0
  rel="$(signed_release)" || rel=/nonexistent
  src="$rel/tools"
  if [ ! -f "$src/app_launcher_install.py" ]; then
    log "app launcher: release has no app_launcher_install.py; skipped"
    return
  fi
  log "app launcher (sandbox for stored apps)"
  d="$(mktemp -d /root/neo-launcher.XXXXXX)"  # install-path-ok: root-only temp folder
  if install -m 0600 "$src/app_launcher_install.py" "$src/app_launcher_root.py" "$d/"; then
    sum="$(sha256sum "$d/app_launcher_root.py" | cut -d' ' -f1)"
    python3 -I "$d/app_launcher_install.py" --release "$rel" --launcher-sha256 "$sum" \
      --apps-user "$APP_USER" 2>&1 | sed 's/^/  /' && ok=1
  fi
  rm -rf "$d"
  [ "$ok" = 1 ] || log "app launcher NOT installed: stored apps will refuse to run, changes to Neo are neither checked nor built, and office documents are not converted for preview"
}

# ---------------------------------------------------------------- 4 hardening
# sshd_check ARGS...: sshd with -t or -T. It wants /run/sshd, which is not there until SSH has started
# once (Ubuntu starts it at the first connection). Then the check gets a /run of its own
# with that folder in it, which no other program sees and which is gone when it ends.
sshd_check() {
  local dir=/run/sshd
  if [ -L "$dir" ] || { [ -e "$dir" ] && [ ! -d "$dir" ]; }; then
    log "  $dir is not a folder: move it away and run this again" >&2; return 1
  elif [ -d "$dir" ]; then
    sshd "$@"
  else
    unshare --mount bash -c 'set -e; mount -t tmpfs -o mode=0755 tmpfs "${1%/*}"; mkdir -m 0755 "$1"; shift; exec sshd "$@"' \
      sshd-check "$dir" "$@" || { log "  the check above ran without $dir, which is there once SSH has started" >&2; return 1; }
  fi
}

sshd_reload() {
  local unit
  for unit in ssh sshd; do
    if systemctl is-active --quiet "$unit"; then systemctl reload "$unit"; return; fi
  done
  log "  sshd: no ssh or sshd service runs now, it reads the new settings when it starts"
}

# ufw_blocks PORT...: from the output of `ufw show added` on stdin, the rules that could keep
# one of these ports out over TCP. A rule names its ports as 22, 22,80, 22:30 or an
# application; without any it means every port.
ufw_blocks() {
  sed "s/ comment '.*//" | awk -v ports="$*" '
    function has(spec, port,   part, n, ends, i) {
      n = split(spec, part, ",")
      for (i = 1; i <= n; i++) {
        if (split(part[i], ends, ":") == 1) ends[2] = ends[1]
        if (port + 0 >= ends[1] + 0 && port + 0 <= ends[2] + 0) return 1
      }
      return 0
    }
    $1 != "ufw" || $2 ~ /^(allow|limit|route)$/ { next }
    {
      dport = proto = side = ""; names = 0
      for (i = 3; i <= NF; i++) {
        if (i == 3 && $i == "out") next
        if ($i == "in" || $i ~ /^log(-all)?$/) continue
        if ($i == "on") i++
        else if ($i == "from" || $i == "to") side = $(i++)
        else if ($i == "proto") proto = $(++i)
        else if ($i == "app") { names = 1; i++ }
        else if ($i == "port") { i++; if (side != "from") dport = $i }
        else if (split($i, short, "/") <= 2 && short[1] ~ /^[0-9,:]+$/) { dport = short[1]; proto = short[2] }
        else names = 1
      }
      if (proto != "" && proto != "tcp" && !names) next
      n = split(ports, port, " ")
      for (i = 1; i <= n; i++) {
        if (names || dport == "" || has(dport, port[i])) { print; next }
      }
    }'
}

# ufw_lets_in PORT...: from the output of `ufw show added` on stdin, what its rules do for
# each of these ports over TCP, as lines "PORT all" (let in from everywhere), "PORT some"
# (from some addresses, network cards or source ports only) or "PORT none". A rule that is
# not of a shape ufw writes, or names an application ufw does not know, is printed after
# "?" instead: then nothing here can be relied on.
ufw_lets_in() {
  local rule want dst src spec part from to port got app="('[^']+'|[^ ]+)" num='[0-9][0-9,:]*'
  local short="^ufw (allow|limit|deny|reject)( out)?( log(-all)?)? (($num)(/(tcp|udp))?|$app)\$"
  local full="^ufw (allow|limit|deny|reject)( in on [^ ]+)?( out on [^ ]+| out)?( log(-all)?)?( from ([^ ]+)( app $app| port $num)?)?( to ([^ ]+)( app $app| port ($num))?)?( proto ([^ ]+))?\$"
  declare -A got=(); for port in "$@"; do got[$port]=none; done
  while IFS= read -r rule; do
    rule="${rule%% comment \'*}"
    case "$rule" in ""|"Added user rules"*|"(None)"|"ufw route "*) continue ;; esac
    want=all spec=""
    if [[ "$rule" =~ $full ]] && [ -n "${BASH_REMATCH[2]}${BASH_REMATCH[6]}${BASH_REMATCH[10]}${BASH_REMATCH[3]}" ]; then
      [ -z "${BASH_REMATCH[3]}" ] && [ "${BASH_REMATCH[2]}" != " in on lo" ] || continue
      src="${BASH_REMATCH[7]:-any}" dst="${BASH_REMATCH[11]:-any}"
      [ -z "${BASH_REMATCH[2]}${BASH_REMATCH[8]}" ] && [ "$src$dst" = anyany ] || want=some
      if [ -n "${BASH_REMATCH[14]}" ]; then spec="${BASH_REMATCH[14]}/${BASH_REMATCH[16]:-tcp}"
      elif [ -n "${BASH_REMATCH[13]}" ]; then spec="app ${BASH_REMATCH[13]}"
      else spec="0:65535/${BASH_REMATCH[16]:-tcp}"; fi
    elif [[ "$rule" =~ $short ]]; then
      [ -z "${BASH_REMATCH[2]}" ] || continue
      if [ -n "${BASH_REMATCH[6]}" ]; then spec="${BASH_REMATCH[6]}/${BASH_REMATCH[8]:-tcp}"
      else spec="app ${BASH_REMATCH[9]}"; fi
    else
      printf '? %s\n' "$rule"; return 0
    fi
    if [[ "$spec" == app\ * ]]; then
      spec="${spec#app }"; spec="${spec#\'}"; spec="${spec%\'}"
      spec="$(LC_ALL=C ufw app info "$spec" 2>/dev/null </dev/null | awk '/^Ports?:/{on=1; next} on && /^ +[0-9]/{print $1}')" || spec=""
      [ -n "$spec" ] || { printf '? %s\n' "$rule"; return 0; }
    fi
    for part in $spec; do
      case "$part" in */tcp) part="${part%/tcp}" ;; */*) continue ;; esac
      for part in ${part//,/ }; do
        from="${part%%:*}" to="${part##*:}"
        for port in "$@"; do
          # The first rule that fits decides: an allow after a deny opens nothing.
          [ "$port" -ge "$from" ] && [ "$port" -le "$to" ] && [[ "${got[$port]}" != @(all|shut) ]] || continue
          if [[ "$rule" =~ ^ufw\ (allow|limit)\  ]]; then got[$port]=$want
          elif [ "$want" = all ]; then got[$port]=shut; fi
        done
      done
    done
  done
  for port in "$@"; do echo "$port ${got[$port]/shut/none}"; done
}

# sshd_not_key_only: how someone could still sign in to SSH without a key, from the settings
# in effect (another file can win over ours) and, for the parts that hold for some users
# or addresses only, from the files. Nothing printed: with a key only.
sshd_not_key_only() {
  local now
  now="$(sshd_check -T -C user=root,host=localhost,addr=127.0.0.1,laddr=127.0.0.1,lport=22,rdomain=none)" ||
    { echo "the settings in effect could not be read"; return 0; }
  awk '{k = tolower($1); v = tolower($2)}
    k == "passwordauthentication" {pw = 1}
    k ~ /^(kbdinteractive|challengeresponse)authentication$/ {kbd = 1}
    k ~ /^(password|kbdinteractive|challengeresponse|gssapi|hostbased|kerberos)authentication$/ && v != "no" {print $1, $2}
    END {if (!pw || !kbd) print "sshd does not say whether passwords are off"}' <<<"$now"
  local f
  for f in /etc/ssh/sshd_config /etc/ssh/sshd_config.d/*.conf; do
    [ -f "$f" ] || continue
    awk -v f="$f" '{sub(/^[ \t]+/, ""); line = $0; gsub(/[="\t]/, " "); k = tolower($1); v = tolower($2)}
      k == "match" {m = line}
      m != "" && (k == "include" || k ~ /^(password|kbdinteractive|challengeresponse|gssapi|hostbased|kerberos)authentication$/ && v != "no") {print line " (under \"" m "\" in " f ")"}
      m == "" && k == "include" && !(f ~ /sshd_config$/ && $0 ~ /^[^ ]+ +(\/etc\/ssh\/)?sshd_config\.d\/\*\.conf *$/) {print line " (in " f ", not looked into)"}' "$f"
  done
  if grep -qsE "^[[:space:]]*(SSHD_OPTS|OPTIONS)=[\"']?[^\"' ]" /etc/default/ssh /etc/sysconfig/sshd; then
    echo "options on sshd's command line (/etc/default/ssh)"
  fi
}

# no_key_for USER: why USER could not sign in to SSH with a key, as the settings in effect and
# the key file are. Nothing printed: with a key it works. Any doubt is a reason.
no_key_for() {
  local user="$1" home file now where="" path
  if [ "$user" = root ]; then file=/root/.ssh/authorized_keys  # install-path-ok: sshd's fixed key location
  else file="$(getent passwd "$user" | cut -d: -f6)/.ssh/authorized_keys"; fi
  home="${file%/.ssh/authorized_keys}"
  # Not a key that has an end date, runs one command only, counts from some addresses only or is an authority's.
  grep -sE '^[^#]*(ssh-(rsa|ed25519)|ecdsa-|sk-)' "$file" | grep -E '^((ssh-|ecdsa-|sk-)|[^[:space:]]+[[:space:]]+(ssh-|ecdsa-|sk-))' |
    grep -viE '^[^[:space:]]*(expiry-time|command|from)=|^[^[:space:]]*cert-authority' >/dev/null ||
    { echo "has no key in ~/.ssh/authorized_keys that always works"; return 0; }
  now="$(sshd_check -T -C "user=$user,host=localhost,addr=127.0.0.1,laddr=127.0.0.1,lport=22,rdomain=none")" ||
    { echo "has a key, but the SSH settings in effect could not be read"; return 0; }
  grep -qixE 'pubkeyauthentication yes' <<<"$now" || { echo "has a key, but SSH does not accept keys (PubkeyAuthentication)"; return 0; }
  ! grep -qi '^authenticationmethods ' <<<"$now" || grep -qiE '^authenticationmethods (any|(.* )?publickey( .*)?)$' <<<"$now" ||
    { echo "has a key, but SSH wants more than a key (AuthenticationMethods)"; return 0; }
  { [ "$user" != root ] || ! grep -qixE 'permitrootlogin (no|forced-commands-only)' <<<"$now"; } &&
    { ! grep -qi '^allowusers ' <<<"$now" || grep -qixF "allowusers $user" <<<"$now"; } ||
    { echo "has a key, but SSH may not let this account in at all (PermitRootLogin, AllowUsers)"; return 0; }
  for path in $(sed -n 's/^authorizedkeysfile //Ip' <<<"$now"); do
    path="${path//%h/$home}"; path="${path//%u/$user}"
    case "$path" in "$file"|.ssh/authorized_keys) where=1 ;; esac
  done
  [ -n "$where" ] || { echo "has a key, but SSH looks for keys in another file (AuthorizedKeysFile)"; return 0; }
  # sshd passes over a key file that others could have changed.
  path="$(find -L "$home" "$home/.ssh" "$file" -maxdepth 0 \( -perm /022 -o ! -user root ! -user "$user" \) 2>&1)" || true
  [ -z "$path" ] || echo "has a key, but SSH may refuse it: others can change $(head -1 <<<"$path")"
}

step_hardening() {
  [ "$HARDEN" = 1 ] || { log "hardening: skipped (--skip-hardening)"; return; }
  log "hardening"
  # Port 22 in any case, and every other port SSH listens on: whoever installs over
  # SSH must still get in once the firewall is on. Not known? Then no firewall.
  local port ports="" used="" seen="" rules lets how="" stay=""
  if command -v sshd >/dev/null; then
    # -C: without it a valid file with "Match LocalPort" is refused; the ports are the same for all
    seen="$(sshd_check -T -C user=root,host=localhost,addr=127.0.0.1,laddr=127.0.0.1,lport=22,rdomain=none)" || die "could not read which ports SSH uses (reason above), so the firewall was not turned on. Put that right and run this again, or add --skip-hardening"
    seen="$(printf '%s\n' "$seen" | awk '$1=="port"{print $2} $1=="listenaddress"{sub(/.*:/, "", $2); print $2}')
$(systemctl show ssh.socket -p Listen --value 2>/dev/null | awk '/Stream/{sub(/.*:/, "", $1); print $1}' || true)"
  fi
  used="$(printf '%s\n' "$seen" | grep -xE '[0-9]+' | sort -un | xargs)" || used=""
  ports="$(printf '22\n%s\n' "$seen" | grep -xE '[0-9]+' | sort -un | xargs)"
  rules="$(LC_ALL=C ufw show added)"
  # shellcheck disable=SC2086  # a list of numbers
  lets="$(ufw_lets_in $ports <<<"$rules")"
  # (Read first, then looked at: 'ufw status | grep -q' now and then took a firewall that is on for off.)
  seen="$(LC_ALL=C ufw status)"
  if grep -q '^Status: active' <<<"$seen"; then
    # A firewall that is on is the admin's: who may reach SSH is decided there already. Only
    # one that lets everything in by default is closed, and only if SSH stays as open as it is.
    how="$(LC_ALL=C ufw status verbose | sed -n 's/^Default: \([a-z]*\) (incoming).*/\1/p')"
    if [ "$how" != allow ]; then
      log "  ufw: already on, nothing changed in it"
      while read -r port seen; do
        case "$port" in "?") log "  WARNING: this rule was not understood, check yourself that SSH is reachable: $seen"; stay="$used"; break ;; esac
        [ "$seen" != all ] && grep -qw "$port" <<<"$used" || continue
        [ "$seen" = some ] || log "  WARNING: SSH uses port $port and no rule in the firewall opens it. If you want it open: ufw allow $port/tcp"
        stay="$stay $port"
      done <<<"$lets"
    # shellcheck disable=SC2086  # a list of numbers
    elif grep -qE '^\?| some$' <<<"$lets" || [ -n "$(ufw_blocks $ports <<<"$rules")" ]; then
      # (An allow for just what a deny rule names would take that rule's place.)
      log "  WARNING: ufw is on and lets everything in, and was left like that: a rule is about who may use SSH (port $ports), or was not understood, and closing the rest could shut you out. Your rules:"
      printf '%s\n' "$rules" | sed 's/^/    /'
    else
      while read -r port seen; do [ "$seen" = all ] || ufw allow "$port/tcp" >/dev/null; done <<<"$lets"
      ufw default deny incoming >/dev/null
      log "  ufw: $(ufw status | head -1), now SSH only (port $ports) and what your own rules open"
    fi
  else
    # In a firewall that is off, a rule that keeps SSH out has never been felt: turning it
    # on would shut out whoever runs this.
    # shellcheck disable=SC2086  # a list of numbers
    seen="$(ufw_blocks $ports <<<"$rules")"
    [ -z "$seen" ] || die "the firewall is off, and turning it on would also turn on a saved rule that can keep SSH (port $ports) out:
$seen
Nothing was changed in the firewall. If you do not want that rule, delete it: put 'delete' after 'ufw' in its line. If you do, turn the firewall on yourself with 'ufw enable'. Then run this again, or add --skip-hardening"
    # Nor is a rule for some addresses only widened, or trusted to include whoever runs this.
    ! grep -qE '^\?| some$' <<<"$lets" || die "the firewall is off, and one of its saved rules opens SSH (port $ports) for some addresses or network cards only, or was not understood:
$rules
Nothing was changed in the firewall: turning it on could shut you out, and opening SSH to everyone is not what that rule says. If the rules are right, turn the firewall on yourself with 'ufw enable'. Then run this again, or add --skip-hardening"
    ufw default deny incoming >/dev/null
    ! grep -qsiE '^DEFAULT_OUTPUT_POLICY="?(drop|reject)' /etc/default/ufw ||
      log "  WARNING: your firewall settings stop outgoing connections, and were left like that. Neo needs them"
    while read -r port seen; do [ "$seen" = all ] || ufw allow "$port/tcp" >/dev/null; done <<<"$lets"
    ufw --force enable >/dev/null
    log "  ufw: $(ufw status | head -1), SSH only (port $ports) and what your own rules open"
  fi
  # Loading the SSH settings can move SSH to a port it does not listen on yet. Not to one
  # the firewall may keep closed.
  seen="$stay" stay=""
  for port in $seen; do
    ss -Hltn 2>/dev/null | awk -v p=":$port" 'substr($4, length($4) - length(p) + 1) == p {on = 1} END {exit !on}' || stay="${stay:+$stay }$port"
  done
  # Key-only SSH ONLY if a key is actually installed: never lock out a box
  # that is still on passwords.
  local keys=0 f me="${SUDO_USER:-root}" nokey=""
  for f in /root/.ssh/authorized_keys /home/*/.ssh/authorized_keys; do  # install-path-ok: sshd's fixed key locations, not an install path
    [ -s "$f" ] && grep -qE '^([^#]*[[:space:]])?(ssh-|ecdsa-|sk-)' "$f" && keys=1
  done
  if [ "$keys" = 1 ] && [ -z "$stay" ] && command -v sshd >/dev/null; then
    nokey="$(no_key_for "$me")"
    # Behind 'su -' is whoever signed in, and that is who has to get in again.
    f="$(logname 2>/dev/null)" || f="$me"
    if [ -z "$nokey" ] && [ "$f" != "$me" ]; then me="$f"; nokey="$(no_key_for "$me")"; fi
  fi
  if ! command -v sshd >/dev/null; then
    log "  sshd: no SSH server here, nothing to set"
  elif [ -n "$stay" ]; then
    log "  WARNING: SSH settings left as they are, passwords included: loading them would move SSH to port $stay, which the firewall may keep closed. Open that port, then run this again"
  elif [ -n "$nokey" ]; then
    log "  WARNING: SSH settings left as they are, passwords included: $me, who runs this, $nokey, and could be shut out. Put that right, then run this again"
  elif [ "$keys" = 1 ]; then
    local conf=/etc/ssh/sshd_config.d/20-neo-hardening.conf
    cat > "$conf.tmp" <<'EOF'
# neo/install/install.sh: key-only SSH (keys were present at install time)
PasswordAuthentication no
KbdInteractiveAuthentication no
PermitRootLogin prohibit-password
PermitEmptyPasswords no
X11Forwarding no
MaxAuthTries 4
EOF
    # Checked and loaded on every run: an earlier one may have ended between the two.
    [ ! -e "$conf.old" ] || mv "$conf.old" "$conf"
    [ ! -e "$conf" ] || cp -p "$conf" "$conf.old"
    mv "$conf.tmp" "$conf"
    if ! sshd_check -t || ! sshd_reload; then
      rm -f "$conf"; [ ! -e "$conf.old" ] || mv "$conf.old" "$conf"
      die "the key-only SSH settings were not checked or could not be loaded (reason above), so $conf is as it was before. Put that right and run this again, or add --skip-hardening"
    fi
    rm -f "$conf.old"
    seen="$(sshd_not_key_only)"
    if [ -z "$seen" ]; then
      log "  sshd: key-only"
    else
      log "  WARNING: SSH is NOT known to be key-only. $conf is in place, but signing in without a key may still work:"
      printf '%s\n' "$seen" | sed 's/^/    /'
    fi
  else
    log "  sshd: no authorized_keys found — password auth left as-is (add a key, re-run)"
  fi
  cat > /etc/apt/apt.conf.d/20auto-upgrades <<'EOF'
APT::Periodic::Update-Package-Lists "1";
APT::Periodic::Unattended-Upgrade "1";
EOF
  systemctl enable --now unattended-upgrades >/dev/null 2>&1 || true
  log "  unattended-upgrades: on"
}

# ---------------------------------------------------------------- 5 layout
# svc_dir MODE DIR...: folders of the service user inside its own $NEO_DATA. That
# user makes them: `install -d` as root would follow a link it left there and
# hand over whatever the link points at.
svc_dir() {
  local mode="$1" d; shift
  for d in "$@"; do
    if [ -e "$d" ] && [ "$(stat -L -c %U -- "$d")" != "$SVC" ]; then
      # Never handed over: under this name that user could have put one of root's
      # folders. The web root is root's after an update, and that is fine.
      [ "$d" = "$NEO_WEB_ROOT" ] || log "  WARNING: $d does not belong to $SVC, so Neo cannot write there. If it is a disk you added: chown $SVC:$SVC $d"
      continue
    fi
    as_svc install -d -m "$mode" "$d" || die "$d cannot be used as a folder of $SVC"
  done
}

step_layout() {
  log "layout $NEO_PREFIX $NEO_DATA $NEO_ETC (web root $NEO_WEB_ROOT)"
  install -d -m 0755 -o root -g root "$NEO_PREFIX" "$NEO_PREFIX/releases" "$NEO_PREFIX/venvs" "$NEO_PREFIX/bin"
  # 0711: nginx (www-data) may traverse to www/ but not list the
  # data root; everything else below it is 0750/0700.
  install -d -m 0711 -o "$SVC" -g "$SVC" "$NEO_DATA"
  svc_dir 0750 "$NEO_DATA/home" "$NEO_DATA/workspaces" "$NEO_DATA/web-data" \
               "$NEO_DATA/jobs" "$NEO_DATA/static" "$NEO_DATA/voice" \
               "$NEO_DATA/logs" "$NEO_DATA/apps"
  case "$NEO_WEB_ROOT" in
    "$NEO_DATA"/*) svc_dir 0755 "$NEO_WEB_ROOT" ;;
    *) install -d -m 0755 -o "$SVC" -g "$SVC" "$NEO_WEB_ROOT" ;;
  esac
  if [ -L "$NEO_ACME_ROOT" ]; then die "$NEO_ACME_ROOT is a link; remove it and run this again"; fi
  [ -d "$NEO_ACME_ROOT" ] || mkdir -p -m 0755 "$NEO_ACME_ROOT"
  svc_dir 0700 "$NEO_DATA/credentials"
  # "Forgot password?" mail the web app hands to the root relay unit
  # (neo-password-mail.path); its existence is what tells the app the unit is there.
  svc_dir 0700 "$NEO_DATA/password-mail"
  svc_dir 0700 "$NEO_DATA/app-key-changes"      # names of apps that lost a key (neo-app-keys.path)
  # Not in $NEO_DATA: the service user owns that folder and could swap these.
  install -d -m 0700 -o root -g root "$NEO_PREFIX/snapshots" "$NEO_PREFIX/downloads"
  install -d -m 0750 -o root -g "$SVC" "$NEO_ETC"
  chmod 0755 "$NEO_PREFIX"
}

# ---------------------------------------------------------------- 6 trust
fetch() {  # url-or-path dest
  case "$1" in
    http://*|https://*) curl -fsSL --retry 3 "$1" -o "$2" ;;
    file://*) cp "${1#file://}" "$2" ;;
    *) cp "$1" "$2" ;;
  esac
}

verify_sig() {  # tarball sigfile pubkey — ed25519 over the RAW sha256 digest
  local t; t="$(mktemp -d)"
  openssl dgst -sha256 -binary "$1" > "$t/digest"
  base64 -d "$2" > "$t/sig" 2>/dev/null || cp "$2" "$t/sig"
  if openssl pkeyutl -verify -pubin -inkey "$3" -rawin -in "$t/digest" -sigfile "$t/sig" >/dev/null 2>&1; then
    rm -rf "$t"; return 0
  fi
  rm -rf "$t"; return 1
}

key_fingerprint() {  # pubkey: the same form neo/release/signing.py and Settings > Releases show (sha256 of the raw 32 bytes)
  echo "ed25519:$(openssl pkey -pubin -in "$1" -outform DER 2>/dev/null | tail -c 32 | sha256sum | cut -c1-16)"
}

step_trust() {
  if [ -n "$PUBKEY" ]; then
    openssl pkey -pubin -in "$PUBKEY" -noout 2>/dev/null || die "$PUBKEY is not a PEM public key"
    if [ -f "$NEO_ETC/publisher.pub" ] && ! cmp -s "$PUBKEY" "$NEO_ETC/publisher.pub"; then
      die "a DIFFERENT publisher key is already pinned at $NEO_ETC/publisher.pub; refusing to replace it (remove it by hand if you really mean to re-key)"
    fi
    install -m 0644 -o root -g root "$PUBKEY" "$NEO_ETC/publisher.pub"
  fi
  log "publisher key pinned: $(key_fingerprint "$NEO_ETC/publisher.pub")"
  local name; name="$(basename "${ARTIFACT%%\?*}")"
  case "$name" in neo-*.tar.zst|neo-*.tar.gz) ;; *) die "artifact must be neo-<version>.tar.zst|.tar.gz (got $name)" ;; esac
  # Root-only folder: what was verified is what gets unpacked.
  TARBALL="$NEO_PREFIX/downloads/$name"
  SIGFILE="$TARBALL.sig"
  if [ "$(readlink -f "$ARTIFACT" 2>/dev/null)" != "$TARBALL" ]; then
    fetch "$ARTIFACT" "$TARBALL"
    fetch "$ARTIFACT.sig" "$SIGFILE"
  fi
  verify_sig "$TARBALL" "$SIGFILE" "$NEO_ETC/publisher.pub" \
    || die "SIGNATURE VERIFICATION FAILED for $name against the pinned key — nothing was installed"
  log "artifact $name: signature OK (sha256 $(sha256sum "$TARBALL" | cut -c1-16)…)"
  VERSION="${name#neo-}"; VERSION="${VERSION%.tar.zst}"; VERSION="${VERSION%.tar.gz}"
  # The verified artifact's own updater does the install.
  STAGE="$(mktemp -d)"
  case "$name" in
    *.zst) zstd -dc -q "$TARBALL" | tar -x -C "$STAGE" "neo-$VERSION/neo/install" ;;
    *)     tar -xzf "$TARBALL" -C "$STAGE" "neo-$VERSION/neo/install" ;;
  esac
  # The upload-limit renderer (render_upload_conf) and the stdlib-only pieces
  # it imports. Optional: an older release without it keeps the fallback.
  local m; m=()
  for f in neo/__init__.py neo/core/__init__.py neo/core/config.py neo/core/upload_limit.py; do
    m+=("neo-$VERSION/$f")
  done
  case "$name" in
    *.zst) zstd -dc -q "$TARBALL" | tar -x -C "$STAGE" "${m[@]}" 2>/dev/null || true ;;
    *)     tar -xzf "$TARBALL" -C "$STAGE" "${m[@]}" 2>/dev/null || true ;;
  esac
  INSTALL_SRC="$STAGE/neo-$VERSION/neo/install"
  # What a person reads. Only shown: files and checks use the build number.
  SHOWN="$VERSION"
  local rname=""
  [ ! -f "$INSTALL_SRC/RELEASE_NAME" ] || rname="$(head -c 40 "$INSTALL_SRC/RELEASE_NAME" | head -n 1)"
  [[ ! "$rname" =~ ^[0-9]{1,3}(\.[0-9]{1,3}){1,3}$ ]] || SHOWN="Neo $rname (build $VERSION)"
  [ -f "$INSTALL_SRC/neo_update.py" ] || die "artifact has no neo/install/neo_update.py"
}

# ---------------------------------------------------------------- upload cap
# /etc/nginx/neo-upload.conf: client_max_body_size from NEO_MAX_UPLOAD_MB
# (default 1024 MiB per file) in neo.env, so nginx never sits below the app's
# own cap. Both vhosts include it; rendered before ANY nginx -t (access runs
# first) and again after step_env, so a re-run applies a changed value.
NEO_UPLOAD_CONF="${NEO_UPLOAD_CONF:-/etc/nginx/neo-upload.conf}"
render_upload_conf() {
  local py="${STAGE:-/nonexistent}/neo-${VERSION:-x}/neo/core/upload_limit.py" envf=()
  [ -f "$NEO_ETC/neo.env" ] && envf=(--env-file "$NEO_ETC/neo.env")
  [ -f "$py" ] || py="$(signed_release 2>/dev/null)/neo/core/upload_limit.py" || true
  if [ -f "$py" ] && python3 -I "$py" nginx "${envf[@]}" --out "$NEO_UPLOAD_CONF" >/dev/null; then
    log "upload cap: $(python3 -I "$py" show "${envf[@]}")"
  elif [ ! -f "$NEO_UPLOAD_CONF" ]; then
    log "upload cap: renderer unavailable; writing the 1024 MB default"
    printf 'client_max_body_size 1040m;\nclient_body_timeout 300s;\n' > "$NEO_UPLOAD_CONF"
    chmod 0644 "$NEO_UPLOAD_CONF"
  fi
}

# ---------------------------------------------------------------- 7 access
# Direct only when it is proven: see access.sh. --access private never opens
# a port; --access tailscale keeps the tailnet name step_tailscale found.
step_access() {
  case "$ACCESS" in private|tailscale) log "access: private (--access $ACCESS)"; return 0 ;; esac
  if [ ! -f "$INSTALL_SRC/access.sh" ]; then log "access: this release has no access.sh; staying private"; return 0; fi
  # shellcheck source=access.sh
  . "$INSTALL_SRC/access.sh"
  local host="" ip
  if [ -n "$DOMAIN" ]; then
    host="$DOMAIN"
  elif ip="$(neo_public_ipv4)"; then
    host="$(neo_sslip_host "$ip")"
  else
    log "access: no public IPv4 on this server (behind NAT?); staying private"
    return 0
  fi
  if neo_access_direct "$host" "$INSTALL_SRC"; then
    ACCESS_KIND=direct
    BASE="https://$NEO_ACCESS_HOST"
    log "access: direct at $BASE (ports 80/443 open, this name only)"
  else
    [ -z "$DOMAIN" ] || log "  check that DNS for $DOMAIN points at this server and port 80 is reachable, then re-run"
  fi
}

# ---------------------------------------------------------------- 8 env
env_default() {  # append KEY=VALUE only if KEY is absent; never rewrite
  grep -qE "^$1=" "$NEO_ETC/neo.env" 2>/dev/null || printf '%s=%s\n' "$1" "$2" >> "$NEO_ETC/neo.env"
}

step_env() {
  log "env $NEO_ETC/neo.env (existing keys never rewritten)"
  if [ ! -f "$NEO_ETC/neo.env" ]; then
    install -m 0640 -o root -g "$SVC" /dev/null "$NEO_ETC/neo.env"
    printf '# Neo instance env — generated by install.sh %s. Secrets are random and\n# local to this box. Edit values in place; re-running install.sh only appends.\n' \
      "$(date -u +%F)" >> "$NEO_ETC/neo.env"
  fi
  # --- layout (the same values are in <release>/.neo-layout)
  env_default NEO_HOME "$NEO_HOME"
  env_default NEO_DATA "$NEO_DATA"
  env_default NEO_USER "$SVC"
  env_default NEO_ENV_FILE "$NEO_ETC/neo.env"
  env_default NEO_CREDS_DIR "$NEO_DATA/credentials"
  env_default NEO_WEB_ROOT "$NEO_WEB_ROOT"
  env_default NEO_STATE_DB "$NEO_DATA/state.db"
  env_default WORKSPACE_BASE "$NEO_DATA/workspaces"
  env_default NEO_SETUP_TOKEN_FILE "$NEO_DATA/setup-token.sha256"
  env_default NEO_TURN_USER_PREFIX "$TURN_PREFIX"
  env_default NEO_TURN_GROUP "$TURN_GROUP"
  # --- environment & isolation
  env_default VULCAN_ENV "$ENV_MODE"     # anything but prod: env_guard blocks outbound sends
  # VULCAN_MULTI_USER is written by step_turn_pool: multi-user ONLY with turn
  # isolation.
  env_default NEO_APP_RUN_USER "$APP_USER"   # app_runner refuses without it
  env_default ECHO_SCHEDULED_JOBS 0      # the publisher's business cron is not this org's
  env_default ECHO_SEAT_ONLY 1
  # --- secrets: fresh, random, this box only
  env_default VULCAN_SESSION_SECRET "$(openssl rand -hex 32)"
  env_default ECHO_APPROVAL_SECRET "$(openssl rand -hex 32)"
  # --- org identity: empty/placeholder until the first admin sets it up
  # PRIMARY/ADMIN user come ONLY from --admin (the dev-login path). The
  # interactive answer (--admin-email) is a /setup PREFILL, never an account:
  # with VULCAN_MULTI_USER=1 every Store() boot seeds ECHO_PRIMARY_USER as an
  # owner row, so writing it here made a password-less admin before
  # step_first_admin ran; that step then saw "an admin already exists" and
  # issued no setup link, so the admin never chose a password (
  # first real install). /setup records primary_user_email when it finishes.
  local who="${ADMIN:-$ADMIN_EMAIL}"
  env_default ECHO_PRIMARY_USER "$ADMIN"
  env_default VULCAN_ALLOWED_EMAILS "$who"
  env_default VULCAN_ALLOWED_DOMAINS ""
  env_default ECHO_OWNER_NOTIFY_EMAIL "$who"
  env_default ECHO_ADMIN_USER "$ADMIN"
  env_default MS_GRAPH_ADMIN_EMAILS ""
  env_default ECHO_REQUESTER_DOMAINS "example.invalid"
  env_default ECHO_EMAIL_ADDRESSES "echo@example.invalid"
  env_default ECHO_MAILBOX "echo@example.invalid"
  env_default SUPPORT_ADDRESS "support@example.invalid"
  env_default SUPPORT_INTERNAL_DOMAINS "example.invalid"
  env_default SUPPORT_SWEEP_MAILBOX "support@example.invalid"
  env_default TRIAGE_TENANT_DOMAIN "example.invalid"
  # --- where it lives (loopback until a tailnet/tunnel name exists)
  env_default ECHO_PUBLIC_BASE "$BASE"
  env_default VULCAN_PUBLIC_URL "$BASE"
  env_default ECHO_WEB_URL "$BASE/app"
  env_default ECHO_PUBLIC_ORIGIN "$BASE"
  env_default TZ "${TZ_NAME:-UTC}"
  [ -z "$FEED" ] || env_default NEO_FEED_URL "$FEED"
  # Where the desktop apps this release lists are downloaded from.
  if [ -z "$FEED" ] && [[ "${NEO_DESKTOP_FEED_URL:-}" =~ ^https://[A-Za-z0-9./:_-]+$ ]]; then
    env_default NEO_DESKTOP_FEED_URL "$NEO_DESKTOP_FEED_URL"
    # An open install: the same feed has the releases, readable without an invite.
    env_default NEO_FEED_URL "$NEO_DESKTOP_FEED_URL"
  fi
  # The ONE rewrite: a direct install that now has an https name replaces the
  # loopback (or an older) public address. Only these four keys, only to a
  # validated https://<host> (access.sh checked the host).
  if [ "$ACCESS_KIND" = direct ]; then
    local k
    for k in ECHO_PUBLIC_BASE VULCAN_PUBLIC_URL ECHO_PUBLIC_ORIGIN; do
      sed -i -E "s#^$k=.*#$k=$BASE#" "$NEO_ETC/neo.env"
    done
    sed -i -E "s#^ECHO_WEB_URL=.*#ECHO_WEB_URL=$BASE/app#" "$NEO_ETC/neo.env"
  fi
  # A later --admin on a re-run must still be allowed to sign in.
  if [ -n "$ADMIN" ] && ! grep -qE "^VULCAN_ALLOWED_EMAILS=(.*,)?$ADMIN(,|$)" "$NEO_ETC/neo.env"; then
    sed -i -E "s/^VULCAN_ALLOWED_EMAILS=(.*)$/VULCAN_ALLOWED_EMAILS=\1,$ADMIN/; s/^VULCAN_ALLOWED_EMAILS=,/VULCAN_ALLOWED_EMAILS=/" "$NEO_ETC/neo.env"
  fi
  chown root:"$SVC" "$NEO_ETC/neo.env"; chmod 0640 "$NEO_ETC/neo.env"
  # vault master key (Fernet: 32 random bytes, urlsafe base64)
  local vk="$NEO_DATA/credentials/vault_master.key"
  if [ ! -f "$vk" ]; then
    # Made by the service user: it owns the folder and may have left a link there.
    as_svc bash -c 'set -Ceo pipefail; umask 077
      head -c 32 /dev/urandom | base64 | tr "+/" "-_" | tr -d "\n" > "$1"' _ "$vk" \
      || die "could not create $vk"
  fi
}

# ---------------------------------------------------------------- 8 install
render_unit() {  # template -> dest: fill the @NEO_*@ placeholders
  sed -e "s|@NEO_VENV@|$NEO_HOME/.venv|g" -e "s|@NEO_HOME@|$NEO_HOME|g" \
      -e "s|@NEO_PREFIX@|$NEO_PREFIX|g" -e "s|@NEO_DATA@|$NEO_DATA|g" \
      -e "s|@NEO_ETC@|$NEO_ETC|g" -e "s|@NEO_USER@|$SVC|g" "$1" > "$2.tmp"
  if grep -q '@NEO_[A-Z_]*@' "$2.tmp"; then rm -f "$2.tmp"; die "$1: unrendered placeholder"; fi
  if cmp -s "$2.tmp" "$2"; then rm -f "$2.tmp"; return 1; fi
  chmod 0644 "$2.tmp"; mv "$2.tmp" "$2"
}

CORE_UNITS="neo-web.service neo-sessions.service neo-updater.service neo-updater.timer neo-updater.path
            neo-setup-mail.service neo-setup-mail.path neo-password-mail.service neo-password-mail.path
            neo-app-keys.service neo-app-keys.path"

step_units() {
  log "units + nginx (loopback)"
  local u g changed=0 enable=()
  for u in $CORE_UNITS; do
    render_unit "$INSTALL_SRC/units/$u" "/etc/systemd/system/$u" && changed=1
  done
  for g in $OPTIONAL; do
    for u in $(optional_units "$g"); do
      # A unit whose ExecStart script this release does not ship would only
      # crash-loop (Restart=always): leave it out and say so.
      if [ "$u" = neo-voice-tunnel.service ] && [ ! -f "$INSTALL_SRC/../../tools/voice_tunnel_run.sh" ]; then
        log "  skipping $u: tools/voice_tunnel_run.sh is not in this release"
        continue
      fi
      render_unit "$INSTALL_SRC/units/optional/$u" "/etc/systemd/system/$u" && changed=1
      # a timer drives its service; the standby and the reaper start on demand
      case "$u" in
        *.timer) enable+=("$u") ;;
        neo-web-standby.service|neo-disk-reaper.service) ;;
        *.service) [ -f "$INSTALL_SRC/units/optional/${u%.service}.timer" ] || enable+=("$u") ;;
      esac
    done
  done
  [ "$changed" = 0 ] || systemctl daemon-reload
  systemctl enable neo-web.service neo-sessions.service >/dev/null 2>&1
  systemctl enable --now neo-password-mail.path >/dev/null 2>&1 || true
  systemctl enable --now neo-app-keys.path >/dev/null 2>&1 || log "  could not turn on neo-app-keys.path: an app that runs may keep a key you take away"
  [ ${#enable[@]} = 0 ] || { log "  optional: ${enable[*]}"; systemctl enable "${enable[@]}" >/dev/null 2>&1; }
  render_upload_conf
  sed "s|{{WEB_ROOT}}|$NEO_WEB_ROOT|g" "$INSTALL_SRC/nginx-neo.conf" > /etc/nginx/sites-available/neo
  chmod 0644 /etc/nginx/sites-available/neo
  ln -sf /etc/nginx/sites-available/neo /etc/nginx/sites-enabled/neo
  nginx -t -q
  # restart (not reload): a reload keeps a stale 0.0.0.0:80 listener bound
  systemctl restart nginx
  # the stable updater copy the units run (neo_update refreshes it after
  # every HEALTHY update)
  [ -f "$NEO_PREFIX/bin/neo_update.py" ] || install -m 0755 "$INSTALL_SRC/neo_update.py" "$NEO_PREFIX/bin/neo_update.py"
  if [ -f "$INSTALL_SRC/neo-setup" ]; then   # rendered: it names $NEO_ETC / $NEO_HOME
    render_unit "$INSTALL_SRC/neo-setup" /usr/local/bin/neo-setup || true
    chown root:root /usr/local/bin/neo-setup && chmod 0755 /usr/local/bin/neo-setup
  fi
}

step_install() {
  local cur=""
  [ -L "$NEO_HOME" ] && cur="$(basename "$(readlink -f "$NEO_HOME")")"
  if [ "$cur" = "$VERSION" ]; then
    log "$SHOWN is already current; making sure it is running"
    systemctl start neo-web.service neo-sessions.service
    start_optional
    return
  fi
  local mode=(--first-install)
  [ -n "$cur" ] && mode=() && log "upgrading $cur -> $SHOWN through the updater"
  log "installing $SHOWN (unpack, venvs, snapshot, flip, start, /healthz)"
  set +e
  local voice=()
  case " $OPTIONAL " in *" voice "*) voice=(--voice) ;; esac
  NEO_ROOT="$NEO_PREFIX" NEO_DATA="$NEO_DATA" NEO_ETC="$NEO_ETC" NEO_USER="$SVC" \
    python3 "$INSTALL_SRC/neo_update.py" "${mode[@]}" "${voice[@]}" --artifact "$TARBALL" --sig "$SIGFILE"
  local rc=$?
  set -e
  [ "$rc" = 0 ] || die "install of $SHOWN failed (rc=$rc); see $NEO_DATA/update-status.json and journalctl -u neo-web"
  start_optional
}

# The updater downloads Chromium; the system libraries it needs are the
# distribution's. Playwright knows the list for its own build and for this OS,
# so none is kept here. Runs on every install, also when the release is already
# current: this is how a server that lacks them gets them. Not fatal, like the
# browser itself: everything except browser work runs without it.
step_browser_libs() {
  local py rc=0
  py="$(signed_release)/.venv/bin/python" || true
  [ -x "$py" ] || { log "browser libraries: no app venv; skipped"; return 0; }
  log "browser libraries (Playwright's list for this system); this can take several minutes"
  export DEBIAN_FRONTEND=noninteractive
  apt_in_two_parts "${APT_FETCH_SECS:-600}" "$py" -I -m playwright install-deps chromium || rc=$?
  [ "$rc" != 0 ] || return 0
  BROWSER_LIBS_FIX="$py -I -m playwright install-deps chromium"
  if [ "$rc" = 124 ]; then
    log "  NOT installed: the download took too long (slow package mirror). Going on without them."
  else
    log "  NOT installed: browser scripts will not start until they are. Going on without them."
  fi
  printf '%s\n' "$APT_SAID" | sed 's/^/  /'
}

# Start what was just enabled (timers and long-running optional services).
start_optional() {
  local g u
  for g in $OPTIONAL; do
    for u in $(optional_units "$g"); do
      systemctl is-enabled --quiet "$u" 2>/dev/null && systemctl start "$u" >/dev/null 2>&1 || true
    done
  done
}

step_feed() {
  # Feed or not: this unit is what starts the updater when someone approves a
  # change or presses a button in Settings > Updates.
  systemctl enable --now neo-updater.path >/dev/null 2>&1 || log "  could not turn on neo-updater.path: approved changes will not install"
  [ -n "$FEED" ] || grep -qs '^NEO_FEED_URL=.' "$NEO_ETC/neo.env" || return 0
  systemctl enable --now neo-updater.timer >/dev/null 2>&1
  if [ -n "$INVITE" ] && [ ! -f "$NEO_DATA/feed-client/instance.json" ]; then
    log "redeeming feed invite"
    # A real module, not an inline python -c: the inline call passed
    # data_dir= to FeedClient (its parameter is data_dir_), so every
    # enrollment died with a TypeError that was logged and forgotten.
    # neo/web/tests/test_install_feed_enroll.py runs this exact invocation.
    local out rc=0
    out="$(as_neo "$NEO_HOME/.venv/bin/python" \
          "$NEO_HOME/neo/install/feed_enroll.py" \
          "$FEED" "$INVITE" "$ADMIN_EMAIL" --data-dir "$NEO_DATA" 2>&1)" || rc=$?
    if [ "$rc" = 0 ]; then
      log "  enrolled: $out"
    else
      FEED_WARN="$(printf '%s' "$out" | tail -n 3)"
      log "  invite redemption FAILED (continuing; see the warning at the end)"
    fi
  fi
}

# Run as the service user with the instance env loaded INSIDE that shell, so
# no secret ever lands on a command line (visible in ps).
as_neo() {
  as_svc bash -c 'set -a; . "$0"; set +a; exec "$@"' "$NEO_ETC/neo.env" "$@"
}

# ---------------------------------------------------------------- 10 first admin
# Runs after step_install saw /healthz: the box is up before the mail goes.
step_first_admin() {
  count_admins
  if [ "$ADMINS" != 0 ] && [ -z "$ADMIN" ]; then
    log "first admin: an admin already exists; no setup link issued"
    return
  fi
  if [ -n "$ADMIN" ]; then
    # Dev-login path: the operator named the admin and gets the link.
    SETUP_LINK="$(as_neo "$NEO_HOME/.venv/bin/python" "$NEO_HOME/neo/install/first_admin.py" \
        "$ADMIN" "$BASE")" || die "first admin bootstrap failed"
    return
  fi
  [ -x /usr/local/bin/neo-setup ] || die "this release has no neo-setup; cannot send the setup link"
  write_prefill
  systemctl enable --now neo-setup-mail.path >/dev/null 2>&1 || true
  local kind=private
  case "$BASE" in https://*) kind=direct ;; esac
  if have_mail_path; then log "first admin: emailing the one-time setup link"
  else log "first admin: preparing the one-time setup link (no mail server set)"; fi
  # neo-setup prints "Check <email> to finish setup. You'll need this code: ..."
  # or what to fix; never the link. Shown once in summary(), never written to a file.
  SETUP_MSG="$(/usr/local/bin/neo-setup send --kind "$kind" --base "$BASE" 2>&1)" || true
}

# The terminal's answers, for /setup to prefill (never a secret; deleted by
# /setup on completion). jq builds the JSON so no answer can break quoting.
write_prefill() {
  local am=""
  [ "$ACCESS" != tailscale ] || am=tailscale
  [ "$ACCESS_KIND" != direct ] || am=domain
  jq -n --arg org_name "$ORG_NAME" --arg org_kind "$ORG_KIND" --arg access_mode "$am" \
        --arg public_base_url "$(case "$BASE" in https://*) echo "$BASE" ;; esac)" \
        --arg admin_email "$ADMIN_EMAIL" --arg admin_name "$ADMIN_NAME" --arg timezone "$TZ_NAME" \
    '{org_name:$org_name, org_kind:$org_kind, access_mode:$access_mode,
      public_base_url:$public_base_url, admin_email:$admin_email,
      admin_name:$admin_name, timezone:$timezone} | with_entries(select(.value != ""))' \
    | SVC_STDIN=1 as_svc bash -c 'umask 027; rm -f "$1"; cat > "$1"' _ "$NEO_DATA/setup-prefill.json"
}

# Is there any way for this box to email the setup link? NEO_SMTP_URL in
# neo.env, or an enrolled publisher feed (its relay mails the link).
have_mail_path() {
  grep -qE '^NEO_SMTP_URL=.+' "$NEO_ETC/neo.env" 2>/dev/null && return 0
  [ -f "$NEO_DATA/feed-client/instance.json" ] && return 0
  return 1
}

# A self-hosted box usually has neither: say exactly how to get the link.
no_mail_hint() {
  [ -n "${SETUP_MSG:-}" ] || return 0
  have_mail_path && return 0
  # neo-setup's own message already gives this command: one hint, not two.
  case "$SETUP_MSG" in *"neo-setup link"*) return 0 ;; esac
  echo
  echo "  No mail path on this box (no NEO_SMTP_URL, no publisher relay), so the"
  echo "  setup link was not emailed. Print the first-admin setup link here with:"
  echo "    sudo neo-setup link"
}

summary() {
  local health
  health="$({ curl -fsS -m 5 http://127.0.0.1:8443/healthz 2>/dev/null || echo unreachable; } | plain)"
  echo
  log "DONE — Neo $(basename "$(readlink -f "$NEO_HOME")")"
  echo "  healthz:   $health"
  echo "  listeners: $(ss -ltnH | awk '{print $4}' | grep -E ':(80|443|8443)$' | sort -u | tr '\n' ' ')"
  echo "  status:    python3 $NEO_PREFIX/bin/neo_update.py --status"
  [ -z "$OPTIONAL" ] || echo "  optional:  $OPTIONAL"
  if [ "$ACCESS_KIND" != direct ] && ss -ltnH | awk '{print $4}' | grep -qE '^(0\.0\.0\.0|\[::\]|\*):(80|443|8443)$'; then
    echo "  WARNING: a web port is listening publicly"
  fi
  case "$ACCESS_KIND/$ACCESS" in
    direct/*)     echo "  access:    direct, $BASE (ports 80/443 open for that name only)" ;;
    */tailscale)  echo "  access:    private, on your tailnet${BASE:+ at $BASE}" ;;
    *)            echo "  access:    private (loopback only, no port opened)" ;;
  esac
  if [ -n "${SETUP_LINK:-}" ]; then
    # --admin path only
    echo
    echo "  ONE-TIME SETUP LINK (shown once; reach it through your tunnel/tailnet):"
    echo "    $SETUP_LINK"
  fi
  if [ -n "${SETUP_MSG:-}" ]; then
    echo
    printf '%s\n' "$SETUP_MSG" | sed 's/^/  /'
  fi
  no_mail_hint
  if [ -n "${BROWSER_LIBS_FIX:-}" ]; then
    echo
    echo "  WARNING: the browser libraries are not installed. Neo runs, but its own"
    echo "  browser will not start. Run the installer again, or as root:"
    echo "    $BROWSER_LIBS_FIX"
  fi
  if [ -n "${FEED_WARN:-}" ]; then
    # Loud on purpose: an unenrolled instance still installs and runs, but
    # the updater only sees PUBLIC channels, so it quietly never gets the
    # releases its invite was for. Don't abort; make it impossible to miss.
    echo
    echo "  ======================================================================"
    echo "  WARNING: UPDATE-FEED ENROLLMENT FAILED. This instance is running, but"
    echo "  it will only receive PUBLIC-channel updates until it is enrolled."
    echo "  ----------------------------------------------------------------------"
    printf '%s\n' "$FEED_WARN" | sed 's/^/    /'
    echo "  ----------------------------------------------------------------------"
    echo "  To fix: ask the publisher for a fresh invite if this one is used or"
    echo "  expired, then run (as root):"
    echo "    setsid -w runuser -u $SVC -- $NEO_HOME/.venv/bin/python \\"
    echo "      $NEO_HOME/neo/install/feed_enroll.py \\"
    echo "      '$FEED' '<invite>' '$ADMIN_EMAIL' --data-dir $NEO_DATA </dev/null 2>&1 | cat -v"
    echo "  then: python3 $NEO_PREFIX/bin/neo_update.py --status"
    echo "  ======================================================================"
  fi
}

step_preflight
step_packages
step_tailscale
step_user
step_layout
step_hardening
step_trust
render_upload_conf
step_access
step_env
step_units
step_install
step_browser_libs
step_turn_pool
step_managed_settings
step_turn_firewall
step_app_launcher
step_settings_in_use
step_feed
step_first_admin
rm -rf "${STAGE:-/nonexistent}"
sync  # a power cut from here on loses nothing of the install
summary
