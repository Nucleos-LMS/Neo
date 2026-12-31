#!/bin/bash
# Neo desktop installer for macOS.
#
#   curl -fsSL https://<your server>/static/desktop/install.sh | bash
#
# The server fills __NEO_SERVER__ with its own origin when it serves this file
# (neo/web/routes/desktop_install.py); NEO_SERVER=<origin> overrides. No
# hostname is baked in here.
#
# Installs Neo.app (or updates an existing Echo.app in place) into
# /Applications via curl+tar, which never receives
# macOS's quarantine attribute — so Gatekeeper/Sequoia won't trash the
# (currently unsigned) app the way it does with a browser-downloaded tgz.
set -euo pipefail

SERVER="${NEO_SERVER:-__NEO_SERVER__}"
case "$SERVER" in
  http://*|https://*) ;;
  *) echo "Run the install command shown in your app (it names your server), or set NEO_SERVER=https://<your server>." >&2; exit 1 ;;
esac
SERVER="${SERVER%/}"
BASE="$SERVER/static/desktop"
ARCH="$(uname -m)"
if [ "$ARCH" = "arm64" ]; then
  TGZ="Neo-mac-AppleSilicon.tgz"
else
  TGZ="Neo-mac-Intel.tgz"
fi

# An install from before 0.7.0 lives at /Applications/Echo.app. Keep that
# path (its Dock entry, Login Item and permission grants point at it) and put
# the new bundle there; a fresh machine gets /Applications/Neo.app. Never
# both: the two would share ~/.neo-desktop (or ~/.echo-desktop) and fight over its Chrome.
if [ -d /Applications/Echo.app ]; then
  DEST=/Applications/Echo.app
else
  DEST=/Applications/Neo.app
fi

TMP="$(mktemp -d)"
trap 'rm -rf "$TMP"' EXIT

echo "Downloading Neo ($ARCH)..."
# The first time anyone asks, the server itself may still be getting the app:
# it answers 503 and this waits (up to an hour), or 424 when that failed.
for _ in $(seq 1 360); do
  code="$(curl -sSL -w '%{http_code}' "$BASE/$TGZ" -o "$TMP/neo.tgz" 2>/dev/null)" || code=000
  case "$code" in
    503) head -c 300 "$TMP/neo.tgz"; sleep 10 ;;
    424) head -c 300 "$TMP/neo.tgz" >&2; exit 1 ;;
    *) break ;;
  esac
done
# A server that has not republished since 0.7.0 only has the Echo-* names;
# either archive installs the same way (the first *.app inside is taken).
[ "$code" = 200 ] \
  || curl -fsSL "$BASE/${TGZ/Neo-/Echo-}" -o "$TMP/neo.tgz" \
  || { echo "This server has no desktop app for $ARCH ($BASE/$TGZ)." >&2; exit 1; }
mkdir -p "$TMP/x"
tar -xzf "$TMP/neo.tgz" -C "$TMP/x"
NEW="$(ls -d "$TMP/x"/*.app 2>/dev/null | head -1)"
[ -n "$NEW" ] || { echo "The download held no app bundle." >&2; exit 1; }

# An app built for a newer macOS never opens, and the working one is deleted
# below: refuse first.
NEEDS="$(plutil -extract LSMinimumSystemVersion raw -o - "$NEW/Contents/Info.plist" 2>/dev/null || true)"
HAS="$(sw_vers -productVersion 2>/dev/null || true)"
if [[ "${NEEDS%%.*}" =~ ^[0-9]+$ && "${HAS%%.*}" =~ ^[0-9]+$ ]] && [ "${HAS%%.*}" -lt "${NEEDS%%.*}" ]; then
  echo "Neo needs macOS $NEEDS or newer. This Mac has macOS $HAS. Nothing was changed." >&2; exit 1
fi

echo "Installing to $DEST..."
osascript -e 'tell application "Neo" to quit' >/dev/null 2>&1 || true
osascript -e 'tell application "Echo" to quit' >/dev/null 2>&1 || true
rm -rf "$DEST"
mv "$NEW" "$DEST"

# Belt and braces: strip quarantine if anything stamped it, and clear any
# previously blocked copy still sitting in the Trash.
xattr -dr com.apple.quarantine "$DEST" 2>/dev/null || true
rm -rf ~/.Trash/Echo.app ~/.Trash/Neo.app 2>/dev/null || true

# A bundle that already carries a real Developer ID signature is KEPT as-is.
# Re-signing it ad hoc would destroy the signature, and with it
# the reason to sign at all: TCC grants keyed to team id + bundle id instead of
# one build's cdhash. Same rule as desktop/bundle.js hasDeveloperIdSignature
# (the self-updater): `codesign -dv` names a "Developer ID Application: ...
# (TEAMID)" leaf, a 10-char TeamIdentifier, no ad-hoc signature, AND
# `codesign --verify --deep --strict` passes. Anything else (today's unsigned
# Linux-packaged build, an ad-hoc build, a broken seal) is ad-hoc signed
# exactly as before.
# --- neo-sign:begin
neo_has_developer_id() {
  local app="$1" dv leaf
  dv="$(codesign -dv --verbose=2 "$app" 2>&1)" || return 1
  codesign --verify --deep --strict "$app" >/dev/null 2>&1 || return 1
  if printf '%s\n' "$dv" | grep -Eq '^Signature=adhoc[[:space:]]*$'; then return 1; fi
  leaf="$(printf '%s\n' "$dv" | sed -n 's/^Authority=//p' | head -n 1)"
  printf '%s\n' "$leaf" | grep -Eq '^Developer ID Application: .+\([A-Z0-9]{10}\)[[:space:]]*$' || return 1
  printf '%s\n' "$dv" | grep -Eq '^TeamIdentifier=[A-Z0-9]{10}[[:space:]]*$'
}

if neo_has_developer_id "$DEST"; then
  echo "App carries a valid Developer ID signature: keeping it (no ad-hoc re-sign)."
else
  # Ad-hoc sign locally. The app is built on Linux, which can't run Apple's
  # codesign, so it arrives with a broken/absent signature — and Apple Silicon
  # refuses to launch ANY unsigned native code ("app is damaged" / kill on
  # launch) even with quarantine stripped. An ad-hoc signature (identity "-")
  # needs no developer account and satisfies the arm64 requirement.
  echo "Signing app (local ad-hoc signature)..."
  codesign --force --deep --sign - "$DEST"
  # Then re-sign the OUTER bundle with a stable designated requirement.
  # A bare ad-hoc signature makes macOS tie every privacy grant
  # (Accessibility, Screen Recording, Full Disk Access) to this one build, so the
  # next update voids them all while System Settings still shows them ON.
  # "identifier <bundle id>" holds for every build, so a grant survives updates.
  # Same two steps as desktop/bundle.js macSignSteps (the self-updater).
  BUNDLE_ID="$(/usr/libexec/PlistBuddy -c 'Print :CFBundleIdentifier' "$DEST/Contents/Info.plist" 2>/dev/null || true)"
  if [ -n "$BUNDLE_ID" ]; then
    codesign --force --sign - -r="designated => identifier \"$BUNDLE_ID\"" "$DEST" \
      || echo "WARN: could not apply a stable signing requirement; macOS permissions may need re-granting after updates." >&2
  else
    echo "WARN: no CFBundleIdentifier in $DEST; macOS permissions may need re-granting after updates." >&2
  fi
fi
# --- neo-sign:end

# Point the app at THIS server (desktop/server.js reads serverBase first).
# Always, not only when it is missing: running this server's installer is
# the person saying which server the device belongs to, and a value kept
# from another instance is exactly how a device ended up on the wrong one.
# Switching servers drops the old server's bridge token — it
# is that server's credential and must not be presented to this one; the
# app pairs again on launch.
# Same rule as desktop/config.js resolveConfigDir: ~/.neo-desktop, unless
# only an install from before the rename exists (~/.echo-desktop), which is
# kept where it is.
CONF_DIR="$HOME/.neo-desktop"
if [ ! -d "$CONF_DIR" ] && [ -d "$HOME/.echo-desktop" ]; then
  CONF_DIR="$HOME/.echo-desktop"
fi
CONF="$CONF_DIR/config.json"
mkdir -p "$CONF_DIR" && chmod 700 "$CONF_DIR"
if [ ! -s "$CONF" ]; then
  printf '{"serverBase": "%s"}\n' "$SERVER" > "$CONF"
else
  OLD="$(/usr/bin/plutil -extract serverBase raw -o - "$CONF" 2>/dev/null || true)"
  if [ "${OLD%/}" != "$SERVER" ]; then
    /usr/bin/plutil -remove secret "$CONF" >/dev/null 2>&1 || true
    if ! /usr/bin/plutil -replace serverBase -string "$SERVER" "$CONF" 2>/dev/null; then
      printf '{"serverBase": "%s"}\n' "$SERVER" > "$CONF"
    fi
    [ -n "$OLD" ] && echo "This device was set to $OLD; it now uses $SERVER."
  fi
fi
chmod 600 "$CONF"

echo "Launching Neo..."
open "$DEST"
echo "Done — Neo ($SERVER) is installed and keeps itself up to date automatically."
