# shellcheck shell=bash
# Neo installer: how people reach this box. Sourced by install.sh (functions
# only, nothing runs on source) and by the stub harness in the test suite.
#
# DIRECT when the box can prove it is reachable: it has a public IPv4 (or the
# operator named a --domain), and Let's Encrypt's HTTP-01 challenge to that
# name succeeds. The challenge IS the reachability probe: it only passes if
# the internet can open port 80 on this box by that name. Then:
#   name     <ip-dashed>.sslip.io (resolves to the IP; no DNS to set up), or --domain
#   ports    ufw allows 80/443
#   tls      certbot certonly --webroot, renewed by certbot's own timer
#   nginx    only that name is served: :80 redirects to https (and answers the
#            ACME challenge), :443 has HSTS; a raw IP or any other name gets
#            444 on :80 and a rejected TLS handshake on :443
# PRIVATE otherwise (NAT, no public IP, challenge failed): nginx stays on
# loopback, no port is opened, and anything opened along the way is closed.
#
# Callers read NEO_ACCESS_HOST after neo_access_direct succeeds.

# ACME HTTP-01 webroot (nginx must be able to read it). Certbot writes it as root,
# so every folder above it must be root's: never the data root.
NEO_ACME_ROOT="${NEO_ACME_ROOT:-${NEO_PREFIX:?NEO_PREFIX is not set}/acme}"
NEO_PUBLIC_SITE="${NEO_PUBLIC_SITE:-/etc/nginx/sites-available/neo-public}"
NEO_PUBLIC_LINK="${NEO_PUBLIC_LINK:-/etc/nginx/sites-enabled/neo-public}"
NEO_LE_LIVE="${NEO_LE_LIVE:-/etc/letsencrypt/live}"

_acc_log() { if declare -F log >/dev/null; then log "$*"; else printf '%s\n' "$*"; fi; }

# 0 when $1 is a dotted-quad IPv4 that is routable on the public internet.
neo_is_public_ipv4() {
  local ip="$1" a b c d
  [[ "$ip" =~ ^([0-9]{1,3})\.([0-9]{1,3})\.([0-9]{1,3})\.([0-9]{1,3})$ ]] || return 1
  a=$((10#${BASH_REMATCH[1]})) b=$((10#${BASH_REMATCH[2]}))
  c=$((10#${BASH_REMATCH[3]})) d=$((10#${BASH_REMATCH[4]}))
  [ "$a" -le 255 ] && [ "$b" -le 255 ] && [ "$c" -le 255 ] && [ "$d" -le 255 ] || return 1
  case "$a" in
    0|10|127) return 1 ;;                                   # this-net, private, loopback
    100) [ "$b" -ge 64 ] && [ "$b" -le 127 ] && return 1 ;;  # CGNAT 100.64/10
    169) [ "$b" = 254 ] && return 1 ;;                       # link-local
    172) [ "$b" -ge 16 ] && [ "$b" -le 31 ] && return 1 ;;   # private 172.16/12
    192) { [ "$b" = 168 ] || { [ "$b" = 0 ] && { [ "$c" = 0 ] || [ "$c" = 2 ]; }; }; } && return 1 ;;
    198) { [ "$b" = 18 ] || [ "$b" = 19 ] || { [ "$b" = 51 ] && [ "$c" = 100 ]; }; } && return 1 ;;
    203) [ "$b" = 0 ] && [ "$c" = 113 ] && return 1 ;;       # documentation
  esac
  [ "$a" -ge 224 ] && return 1                              # multicast + reserved
  return 0
}

# The first public IPv4 configured on an interface (no network calls). A box
# behind NAT (only private addresses here) has none: that is the point.
neo_public_ipv4() {
  local ip
  while read -r ip; do
    ip="${ip%%/*}"
    if neo_is_public_ipv4 "$ip"; then printf '%s\n' "$ip"; return 0; fi
  done < <(ip -4 -o addr show scope global 2>/dev/null | awk '{print $4}')
  return 1
}

neo_sslip_host() { printf '%s.sslip.io\n' "${1//./-}"; }

# A DNS host name we will put into nginx config and a certificate: lower-case
# labels, a letter TLD, no IP literal, nothing nginx could read as syntax.
neo_valid_host() {
  local h="$1"
  [ "${#h}" -le 253 ] || return 1
  [[ "$h" =~ ^([a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z]{2,63}$ ]]
}

neo_render_site() {  # template host -> stdout ({{WEB_ROOT}} from NEO_WEB_ROOT)
  neo_valid_host "$2" || return 1
  sed -e "s/{{HOST}}/$2/g" -e "s|{{ACME_ROOT}}|$NEO_ACME_ROOT|g" \
      -e "s|{{WEB_ROOT}}|${NEO_WEB_ROOT:-}|g" "$1"
}

_ufw_has() { ufw status 2>/dev/null | grep -qE "^$1(/tcp)?[[:space:]]+ALLOW"; }

# Undo everything neo_access_direct may have opened. Ports we did not open
# (already allowed before this run) stay as they were.
neo_access_undo() {
  rm -f "$NEO_PUBLIC_LINK" "$NEO_PUBLIC_SITE"
  [ "${_NEO_OPENED_80:-0}" = 1 ] && ufw delete allow 80/tcp >/dev/null 2>&1
  [ "${_NEO_OPENED_443:-0}" = 1 ] && ufw delete allow 443/tcp >/dev/null 2>&1
  _NEO_OPENED_80=0 _NEO_OPENED_443=0
  nginx -t -q >/dev/null 2>&1 && systemctl restart nginx >/dev/null 2>&1
  return 0
}

# neo_access_direct HOST TEMPLATE_DIR -> 0 with the public site live, else 1
# with nothing left open. Idempotent: an existing certificate is reused.
neo_access_direct() {
  local host="$1" src="$2"
  NEO_ACCESS_HOST=""
  if ! neo_valid_host "$host"; then
    _acc_log "  access: '$host' is not a host name; staying private"
    return 1
  fi
  if [ -L "$NEO_ACME_ROOT" ]; then
    _acc_log "  access: $NEO_ACME_ROOT is a link; staying private"
    return 1
  fi
  [ -d "$NEO_ACME_ROOT" ] || mkdir -p -m 0755 "$NEO_ACME_ROOT"
  # A certificate from before the folder moved out of the data root renews in the new one.
  local renewal; renewal="$(dirname "$NEO_LE_LIVE")/renewal/$host.conf"
  # Whatever folder it names: the site below answers only from this one.
  if [ -f "$renewal" ]; then
    sed -i -e "s|^\(webroot_path *= *\)[^,]*\(,\{0,1\}\)\$|\1$NEO_ACME_ROOT\2|" \
      -e "s|^\(${host//./\\.} *= *\)/.*\$|\1$NEO_ACME_ROOT|" "$renewal"
  fi
  _NEO_OPENED_80=0 _NEO_OPENED_443=0
  _ufw_has 80 || { ufw allow 80/tcp >/dev/null && _NEO_OPENED_80=1; }
  _ufw_has 443 || { ufw allow 443/tcp >/dev/null && _NEO_OPENED_443=1; }
  if [ ! -s "$NEO_LE_LIVE/$host/fullchain.pem" ]; then
    # Phase 1: serve ONLY the ACME challenge on :80, then ask for the cert.
    neo_render_site "$src/nginx-neo-acme.conf.tmpl" "$host" > "$NEO_PUBLIC_SITE" || { neo_access_undo; return 1; }
    ln -sf "$NEO_PUBLIC_SITE" "$NEO_PUBLIC_LINK"
    # restart, not reload: a public :80 next to 127.0.0.1:80 needs a fresh bind
    if ! nginx -t -q >/dev/null 2>&1 || ! systemctl restart nginx >/dev/null 2>&1; then
      _acc_log "  access: nginx refused the challenge site; staying private"
      neo_access_undo; return 1
    fi
    if ! command -v certbot >/dev/null 2>&1; then
      DEBIAN_FRONTEND=noninteractive apt-get install -y -qq certbot >/dev/null 2>&1 \
        || { _acc_log "  access: could not install certbot; staying private"; neo_access_undo; return 1; }
    fi
    _acc_log "  access: asking Let's Encrypt for $host (this also proves the box is reachable)"
    if ! certbot certonly --webroot -w "$NEO_ACME_ROOT" -d "$host" --non-interactive \
         --agree-tos --register-unsafely-without-email \
         --deploy-hook "systemctl reload nginx" >/dev/null 2>&1; then
      _acc_log "  access: $host is not reachable from the internet (certificate failed); staying private"
      neo_access_undo; return 1
    fi
  fi
  # Phase 2: the real site, that name only.
  neo_render_site "$src/nginx-neo-public.conf.tmpl" "$host" > "$NEO_PUBLIC_SITE" || { neo_access_undo; return 1; }
  ln -sf "$NEO_PUBLIC_SITE" "$NEO_PUBLIC_LINK"
  if ! nginx -t -q >/dev/null 2>&1 || ! systemctl restart nginx >/dev/null 2>&1; then
    _acc_log "  access: nginx refused the public site; staying private"
    neo_access_undo; return 1
  fi
  # shellcheck disable=SC2034  # read by install.sh
  NEO_ACCESS_HOST="$host"
  return 0
}
