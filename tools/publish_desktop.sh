#!/bin/bash
# Package + publish the Neo desktop app (macOS arm64/x64 + Windows x64), the
# double-clickable Windows installer, and the self-update manifest. Run from anywhere on the VPS:
#
#   bash tools/publish_desktop.sh
#   bash tools/publish_desktop.sh --gate-only   # run the leak gate, publish nothing
#   bash tools/publish_desktop.sh --neutral --out DIR
#       # a build for EVERY instance (tools/neo_release.py --desktop DIR):
#       # no server stamp, written to DIR instead of $NEO_DATA/static/desktop.
#       # Each instance serves it from its own origin and its installer
#       # writes that origin into ~/.neo-desktop/config.json (~/.echo-desktop
#       # on installs from before the rename).
#
#   bash tools/publish_desktop.sh --build-only --out DIR
#       # build into a new DIR and stop. Matters only once an update key is
#       # pinned (desktop/update_pubkey.pem, spare update_pubkey_spare.pem):
#       # the build is left unsigned, its manifest.json is signed elsewhere,
#       # and neo.release.desktop_publish checks that and publishes.
#
# The app is packaged as "Neo" (Neo.app, bundle id com.neo.desktop, Neo.exe)
# from 0.7.0. The Echo-* file names stay as aliases: installed 0.6.x apps and
# install commands already pasted elsewhere fetch those.
#   NEO_DESKTOP_LEGACY_ECHO=0 bash tools/publish_desktop.sh ...
#       # for an instance that never shipped 0.6.x (a new deployment, a public
#       # build): builds and publishes no Echo-* file at all, and the manifest's
#       # plain keys name the Neo archives. Default is ON (see
#       # neo/release/desktop_manifest.py).
#
# Version comes from desktop/package.json — bump it there first; installed
# apps poll /static/desktop/manifest.json (30s after launch, then every 30m)
# and swap themselves in place when the manifest version is newer.
#
# The build tools (the packager and everything it needs) are installed with
# `npm ci` from desktop/package-lock.json into a temporary folder, so every
# package is the locked version with the locked checksum. If that cannot be
# done the build stops; desktop/node_modules is neither used nor changed.
#
# Windows note: @electron/packager 18.3+ edits Neo.exe (icon, product name,
# company, version) with resedit, in plain JavaScript: no wine needed. The
# result is checked by neo/release/win_exe.py.
set -euo pipefail

# The checkout this script lives in (the deployed tree when run as documented).
NEO_HOME="${NEO_HOME:-$(cd "$(dirname "$0")/.." && pwd)}"
# shellcheck disable=SC1091
[ -f "$NEO_HOME/.neo-layout" ] && . "$NEO_HOME/.neo-layout"
REPO="$NEO_HOME"
DESK="$REPO/desktop"
OUT=""
GATE_ONLY=0
NEUTRAL=0
BUILD_ONLY=0
[ "${NEO_DESKTOP_BUILD_ONLY:-}" = 1 ] && BUILD_ONLY=1
while [ $# -gt 0 ]; do
  case "$1" in
    --gate-only) GATE_ONLY=1 ;;
    --neutral) NEUTRAL=1 ;;
    --build-only) BUILD_ONLY=1 ;;
    --out) shift; OUT="$(mkdir -p "$1" && cd "$1" && pwd)" ;;
    *) echo "publish_desktop: unknown argument $1" >&2; exit 2 ;;
  esac
  shift
done
if [ "$BUILD_ONLY" = 1 ] && [ -z "$OUT" ] && [ "$GATE_ONLY" != 1 ]; then
  echo "publish_desktop: --build-only needs --out DIR" >&2; exit 2
fi
# Default destination: the instance's untracked served files
# (neo.core.paths.runtime_static_dir() = $NEO_DATA/static), under desktop/.
if [ -z "$OUT" ] && [ "$GATE_ONLY" != 1 ]; then
  OUT="${NEO_DATA:?set NEO_DATA (or write it to $NEO_HOME/.neo-layout), or pass --out DIR}/static/desktop"
fi

# ---- Leak gate -------------------------------------------------------------
# The desktop app is a client every user installs: it must not carry an org's
# domains, people, numbers or credential paths. Scan exactly what the packager
# picks up (the --ignore list below) BEFORE anything is stamped or built, and
# refuse on any blocking hit. server-default.json is excluded on purpose: it is
# THIS instance's own origin, written below from org data at publish time.
# vendor/ holds third-party binaries (cloudflared) copied in from vendor-cache.
# node_modules/ and build/ are --ignore'd by the packager (package.json has no
# runtime dependencies; build/ is icons), so they never ship.
bash "$REPO/tools/leakgate.sh" --require-roster "$DESK" \
  --exclude 'dist/**' --exclude 'dist-pack/**' --exclude 'vendor-cache/**' \
  --exclude 'node_modules/**' --exclude 'build/**' \
  --exclude 'vendor/**' --exclude 'README*' --exclude 'server-default.json' \
  --exclude 'config.json' --exclude 'chrome-profile/**' --exclude '.echo-desktop/**' --exclude '.neo-desktop/**' \
  --exclude 'out/**' --exclude '*.log' --exclude '.DS_Store' \
  || { echo "publish_desktop: REFUSED by the leak gate — nothing was built or published." >&2; exit 1; }
if [ "$GATE_ONLY" = 1 ]; then
  exit 0
fi

VER=$(node -p "require('$DESK/package.json').version")
PACKAGER_VER=$(sed -nE 's/.*"@electron\/packager": *"([0-9]+\.[0-9]+\.[0-9]+)".*/\1/p' "$DESK/package.json")
[ -n "$PACKAGER_VER" ] \
  || { echo "publish_desktop: REFUSED, desktop/package.json pins no exact @electron/packager version" >&2; exit 1; }
[ -f "$DESK/package-lock.json" ] \
  || { echo "publish_desktop: REFUSED, desktop/package-lock.json is missing: the build tools must come from the lock file" >&2; exit 1; }
ELECTRON_VER=$(python3 -c 'import json, sys
print(json.load(open(sys.argv[1]))["packages"]["node_modules/electron"]["version"])' "$DESK/package-lock.json" 2>/dev/null || true)
[ -n "$ELECTRON_VER" ] \
  || { echo "publish_desktop: REFUSED, desktop/package-lock.json names no electron version" >&2; exit 1; }

# ---- Build tools, from the lock file only ----------------------------------
BUILD_TOOLS="$(mktemp -d "${TMPDIR:-/tmp}/neo-desktop-tools.XXXXXX")"
trap 'rm -rf "$BUILD_TOOLS"' EXIT
cp "$DESK/package.json" "$DESK/package-lock.json" "$BUILD_TOOLS/"
[ ! -f "$DESK/.npmrc" ] || cp "$DESK/.npmrc" "$BUILD_TOOLS/"
echo "Installing the build tools from desktop/package-lock.json (@electron/packager $PACKAGER_VER, Electron $ELECTRON_VER)"
# --ignore-scripts: packaging needs no install script to run.
if ! (cd "$BUILD_TOOLS" && npm ci --include=dev --ignore-scripts --prefer-offline --no-audit --no-fund >&2) \
   || [ ! -f "$BUILD_TOOLS/node_modules/@electron/packager/bin/electron-packager.js" ]; then
  echo "publish_desktop: REFUSED, could not install the build tools from desktop/package-lock.json" \
       "(npm's reason is above). Nothing was built or published. Check that npm is installed and" \
       "can reach its registry, and that package.json and package-lock.json agree" \
       "(cd desktop && npm install --package-lock-only), then run this again." >&2
  exit 1
fi
# The tunnel program runs on every user's computer, so only the exact files named
# in tools/cloudflared.sha256 go into the app.
CF_PINS="$REPO/tools/cloudflared.sha256"
CF_WIN_VER=$(awk '$2 == "cloudflared-windows-amd64.exe" {print $3}' "$CF_PINS" 2>/dev/null || true)
CF_WIN_URL="https://github.com/cloudflare/cloudflared/releases/download/$CF_WIN_VER/cloudflared-windows-amd64.exe"
check_tunnel() {  # <file> <its name in the pin file>
  local want got
  want=$(awk -v n="$2" '$2 == n {print $1}' "$CF_PINS" 2>/dev/null || true)
  got=$(python3 -c 'import hashlib, sys
print(hashlib.sha256(open(sys.argv[1], "rb").read()).hexdigest())' "$1" 2>/dev/null || true)
  if [ -z "$want" ] || [ "$got" != "$want" ]; then
    echo "publish_desktop: REFUSED, $1 is not the $2 that tools/cloudflared.sha256 names." \
         "Nothing was published. Replace it with that version." >&2
    exit 1
  fi
}

# Stamp THIS instance's public origin into the build (desktop/server.js reads
# it when an install has no serverBase of its own). The code carries no
# hostname; the publishing server names itself here. NEO_PUBLIC_BASE_URL
# overrides; empty = the app asks the user for its server.
# neo.release.desktop_local.public_base: an echo.<org> base gives its neo.<org>
# twin when that host serves this same instance (the Echo -> Neo rename).
STAMP_BASE="${NEO_PUBLIC_BASE_URL:-$(cd "$REPO" && "$REPO/.venv/bin/python" -c \
  'from neo.release import desktop_local; print(desktop_local.public_base())' 2>/dev/null || true)}"
# A neutral build names no server at all: the instance that serves it is the
# one its installer points the device at.
if [ "$NEUTRAL" = 1 ]; then STAMP_BASE=""; fi
if [ -n "$STAMP_BASE" ]; then
  printf '{"serverBase": "%s"}\n' "$STAMP_BASE" > "$DESK/server-default.json"
  echo "Desktop build stamped with server $STAMP_BASE"
else
  rm -f "$DESK/server-default.json"
  echo "WARN: no public_base_url — the desktop app will ask for its server on first launch" >&2
fi

# ---- Unsigned-update policy ------------------------
# desktop/updater.js refuses an update it cannot verify against a pinned
# key (desktop/update_pubkey.pem) unless the build carries
# update-policy.json {"allowUnsigned": true}. A --neutral build (a public
# release) never carries it. A per-instance build (this server's own paired
# Macs) carries it only when the publisher says so with
# NEO_DESKTOP_ALLOW_UNSIGNED_UPDATES=1 (neo.release.desktop_local does, by
# default). A per-instance build with neither a pinned key nor the opt-in is
# REFUSED: it would install fine and then never take another remote update,
# stranding every paired Mac on a version only a hand install can move.
rm -f "$DESK/update-policy.json"
if [ "$NEUTRAL" != 1 ] && [ "${NEO_DESKTOP_ALLOW_UNSIGNED_UPDATES:-}" = 1 ]; then
  printf '{"allowUnsigned": true}\n' > "$DESK/update-policy.json"
  echo "Desktop build ALLOWS unsigned updates (NEO_DESKTOP_ALLOW_UNSIGNED_UPDATES=1)"
elif [ "$NEUTRAL" != 1 ] && [ ! -s "$DESK/update_pubkey.pem" ] && [ ! -s "$DESK/update_pubkey_spare.pem" ]; then
  echo "publish_desktop: REFUSED, no update key is pinned (desktop/update_pubkey.pem) and" \
       "NEO_DESKTOP_ALLOW_UNSIGNED_UPDATES is not 1: devices running this build would refuse" \
       "every later update. Pin a key, or set NEO_DESKTOP_ALLOW_UNSIGNED_UPDATES=1 for this" \
       "server's own fleet." >&2
  exit 1
fi

# ---- macOS signing -----------------------------------------------
# A browser download is quarantined, and macOS calls an app with no valid
# signature "damaged" with no way past it but Terminal. So Neo.app is signed
# HERE, on Linux, with rcodesign (neo/release/desktop_sign.py): ad-hoc by
# default; Developer ID + notarization once NEO_DESKTOP_SIGN=developer-id and
# the cert/key files exist (see that module). A neutral build (the one a
# release ships) refuses to continue when signing is impossible, unless the
# operator turned it off on purpose (NEO_DESKTOP_SIGN=off). A per-instance
# publish only warns and ships the .tgz files exactly as before.
SIGN_PY=(env PYTHONPATH="$REPO" python3 -m neo.release.desktop_sign)
MANIFEST_PY=(env PYTHONPATH="$REPO" python3 -m neo.release.desktop_manifest)
# 1 = also package + publish the pre-0.7.0 Echo-* aliases (the default).
LEGACY_ECHO="$("${MANIFEST_PY[@]}" legacy)"
echo "Legacy Echo aliases: $([ "$LEGACY_ECHO" = 1 ] && echo on || echo off)"
mapfile -t ARCHIVE_NAMES < <("${MANIFEST_PY[@]}" names --legacy "$LEGACY_ECHO")
# ---- Update keys -------------------------------------------------------------
# Checked before anything is built. A pinned file that is not a key, or a
# publish nobody can sign, would leave devices refusing every later update.
PINNED="$("${MANIFEST_PY[@]}" keys --desk "$DESK")" \
  || { echo "publish_desktop: REFUSED, a pinned update key is unusable" >&2; exit 1; }
if [ "$PINNED" != 0 ] && [ -z "${NEO_DESKTOP_SIGNING_KEY:-}" ]; then
  if [ "$BUILD_ONLY" != 1 ]; then
    echo "refusing to publish: desktop/update_pubkey.pem is pinned but NEO_DESKTOP_SIGNING_KEY is unset." \
         "Use --build-only --out DIR, sign manifest.json elsewhere, then neo.release.desktop_publish." >&2
    exit 1
  fi
  if [ -e "$OUT/manifest.json" ]; then
    echo "publish_desktop: REFUSED, $OUT already holds a build; --build-only needs a new folder" >&2
    exit 1
  fi
fi
# ---- end update keys ---------------------------------------------------------
SIGN_MODE=""
NOTARIZE=0
if SIGN_STATUS="$("${SIGN_PY[@]}" status 2>&1)"; then
  SIGN_MODE="$(printf '%s' "$SIGN_STATUS" | python3 -c 'import json,sys; print(json.load(sys.stdin)["mode"])')"
  NOTARIZE="$(printf '%s' "$SIGN_STATUS" | python3 -c 'import json,sys; print(1 if json.load(sys.stdin)["notarize"] else 0)')"
else
  if [ "$NEUTRAL" = 1 ]; then
    echo "publish_desktop: REFUSED, macOS signing is not possible: $SIGN_STATUS" >&2
    exit 1
  fi
  echo "WARN: macOS signing unavailable ($SIGN_STATUS); publishing the .tgz files only, no .zip download" >&2
fi
[ "$SIGN_MODE" = "off" ] && SIGN_MODE=""
if [ "$SIGN_MODE" != "developer-id" ]; then
  echo "WARN: macOS archives are not Developer ID signed (mode: ${SIGN_MODE:-none}); Macs running a" \
       "Developer ID build will REFUSE this update (task 4297). Set NEO_DESKTOP_SIGN=developer-id to reach them." >&2
fi
MAC_ZIP_ARGS=()

cd "$DESK"
for ARCH in arm64 x64; do
  # Bundle the right-arch cloudflared at vendor/cloudflared — the bridge
  # checks there FIRST (bridge.js detectCloudflaredPath), so Macs without
  # brew/cloudflared work out of the box (the Mac mini failure).
  CF_ARCH=$([ "$ARCH" = "arm64" ] && echo arm64 || echo amd64)
  if [ -f "vendor-cache/cloudflared-darwin-$CF_ARCH" ]; then
    mkdir -p vendor
    cp "vendor-cache/cloudflared-darwin-$CF_ARCH" vendor/cloudflared
    check_tunnel vendor/cloudflared "cloudflared-darwin-$CF_ARCH"
    chmod +x vendor/cloudflared
  else
    echo "WARN: vendor-cache/cloudflared-darwin-$CF_ARCH missing — packaging without bundled cloudflared" >&2
    rm -rf vendor
  fi
  # --extend-info merges desktop/Info.extend.plist into Neo.app's Info.plist.
  # NSAppleEventsUsageDescription lives there: without it macOS denies the
  # relay's osascript send with -1743 and never shows the Automation consent
  # prompt, so the user can't grant it even if they want to.
  node "$BUILD_TOOLS/node_modules/@electron/packager/bin/electron-packager.js" . Neo --platform=darwin --arch=$ARCH --electron-version="$ELECTRON_VER" --out=dist-pack \
    --overwrite --icon=build/icon.icns --extend-info=Info.extend.plist \
    --app-bundle-id=com.neo.desktop --helper-bundle-id=com.neo.desktop.helper \
    --protocol=neo --protocol-name=Neo \
    --ignore="^/dist" --ignore="^/dist-pack" --ignore="^/node_modules" \
    --ignore="^/vendor-cache" \
    --ignore="^/build" --ignore="^/README" >/dev/null
  # --protocol registers neo:// (CFBundleURLTypes): the web app's "Connect
  # this Mac" link opens neo://connect?server=<origin> (desktop/deeplink.js).
  if [ -n "$SIGN_MODE" ]; then
    "${SIGN_PY[@]}" sign "dist-pack/Neo-darwin-$ARCH/Neo.app" >/dev/null \
      || { echo "publish_desktop: REFUSED, signing Neo.app ($ARCH) failed" >&2; exit 1; }
    MAC_NAME=$([ "$ARCH" = "arm64" ] && echo AppleSilicon || echo Intel)
    "${SIGN_PY[@]}" zip "dist-pack/Neo-darwin-$ARCH/Neo.app" "dist-pack/Neo-mac-$MAC_NAME.zip" >/dev/null \
      || { echo "publish_desktop: REFUSED, zipping Neo.app ($ARCH) failed" >&2; exit 1; }
    MAC_ZIP_ARGS+=(--zip "$ARCH=Neo-mac-$MAC_NAME.zip")
    echo "Neo.app ($ARCH) signed ($SIGN_MODE) and zipped"
  fi
  # The .tgz the installer and the self-updater take: the bundle signed above,
  # as is. A Developer ID (and stapled) bundle is installed untouched; an
  # ad-hoc/unsigned one is re-signed ad hoc on the Mac, EXCEPT over a Developer
  # ID install, which refuses it rather than lose its signature (
  # desktop/bundle.js macUpdateSignDecision).
  tar -czf "dist-pack/Neo-$VER-$ARCH.tgz" -C "dist-pack/Neo-darwin-$ARCH" Neo.app
  # The SAME code packaged under the pre-0.7.0 name, for the updaters already
  # in the field: a 0.6.x updater only accepts an archive holding Echo.app and
  # relaunches Contents/MacOS/Echo, and Electron finds its helpers by the
  # executable's name — so a renamed Neo.app would not do. Those installs
  # take this once, get the bundle-aware updater (desktop/bundle.js), and
  # move to the Neo archive (manifest mac.neo) on the next release. The old
  # bundle id is kept here so their macOS permission grants survive the hop.
  if [ "$LEGACY_ECHO" = 1 ]; then
    node "$BUILD_TOOLS/node_modules/@electron/packager/bin/electron-packager.js" . Echo --platform=darwin --arch=$ARCH --electron-version="$ELECTRON_VER" --out=dist-pack \
      --overwrite --icon=build/icon.icns --extend-info=Info.extend.plist \
      --ignore="^/dist" --ignore="^/dist-pack" --ignore="^/node_modules" \
      --ignore="^/vendor-cache" \
      --ignore="^/build" --ignore="^/README" >/dev/null
    tar -czf "dist-pack/Echo-$VER-$ARCH.tgz" -C "dist-pack/Echo-darwin-$ARCH" Echo.app
  fi
done
rm -rf vendor

# ---- Windows (x64) ---------------------------------------------------------
# The cache copy isn't committed (it's ~60MB); fetch it on first publish.
if [ ! -f vendor-cache/cloudflared-windows-amd64.exe ]; then
  echo "Fetching cloudflared-windows-amd64.exe into vendor-cache…"
  if curl -fsSL --retry 3 -o "$BUILD_TOOLS/cloudflared.exe" "$CF_WIN_URL"; then
    check_tunnel "$BUILD_TOOLS/cloudflared.exe" cloudflared-windows-amd64.exe
    cp "$BUILD_TOOLS/cloudflared.exe" vendor-cache/cloudflared-windows-amd64.exe
  else
    echo "WARN: could not fetch Windows cloudflared — packaging without it" >&2
  fi
fi
if [ -f vendor-cache/cloudflared-windows-amd64.exe ]; then
  mkdir -p vendor
  cp vendor-cache/cloudflared-windows-amd64.exe vendor/cloudflared.exe
  check_tunnel vendor/cloudflared.exe cloudflared-windows-amd64.exe
else
  rm -rf vendor
fi
node "$BUILD_TOOLS/node_modules/@electron/packager/bin/electron-packager.js" . Neo --platform=win32 --arch=x64 --electron-version="$ELECTRON_VER" --out=dist-pack \
  --overwrite --icon=build/icon.ico --app-copyright=Neo \
  --win32metadata.CompanyName=Neo --win32metadata.ProductName=Neo \
  --win32metadata.FileDescription=Neo \
  --ignore="^/dist" --ignore="^/dist-pack" --ignore="^/node_modules" \
  --ignore="^/vendor-cache" \
  --ignore="^/build" --ignore="^/README" >/dev/null
# A public build must not go out looking like plain Electron; this server's own
# publish only warns, so an icon problem never blocks an update.
if ! PYTHONPATH="$REPO" python3 -m neo.release.win_exe \
    dist-pack/Neo-win32-x64/Neo.exe --icon build/icon.ico --version "$VER"; then
  if [ "$NEUTRAL" = 1 ]; then
    echo "publish_desktop: REFUSED, Neo.exe does not carry Neo's icon and details." >&2
    exit 1
  fi
  echo "WARN: Neo.exe does not carry Neo's icon and details" >&2
fi
# Archive a single top-level "Neo" dir — the updater (desktop/bundle.js) and
# the installers extract and expect exactly that name.
rm -rf dist-pack/win-stage
mkdir -p dist-pack/win-stage
cp -a dist-pack/Neo-win32-x64 dist-pack/win-stage/Neo
tar -czf "dist-pack/Neo-$VER-win-x64.tgz" -C dist-pack/win-stage Neo
# The pre-0.7.0 shape (Neo\Echo.exe) for 0.6.x updaters and old install
# commands. On Windows a rename is enough: nothing there looks the exe up by
# name, and the new updater keeps whatever exe name an install already has.
if [ "$LEGACY_ECHO" = 1 ]; then
  mv dist-pack/win-stage/Neo dist-pack/win-stage/Echo
  mv dist-pack/win-stage/Echo/Neo.exe dist-pack/win-stage/Echo/Echo.exe
  tar -czf "dist-pack/Echo-$VER-win-x64.tgz" -C dist-pack/win-stage Echo
fi
rm -rf dist-pack/win-stage vendor

# ---- Windows: the double-clickable installer -------------------------------
# A normal person should download one file and run it, not paste a command
# into PowerShell. Built with plain makensis — NOT
# electron-builder's nsis target, which shells out to wine for exe metadata
# and refuses to build without it. makensis is a native Linux binary and
# needs nothing; it packs the SAME @electron/packager output as the tgz
# above (asar-free, so the bundled cloudflared.exe stays executable).
#
# makensis comes from electron-builder's binaries cache. If it isn't there,
# populate it once with:  npx electron-builder --win nsis --x64  (it will
# fail on wine AFTER downloading nsis — that is fine, we only want the
# download). Missing makensis is a WARNING, not a failure: the tgz + the
# PowerShell installer still publish.
MAKENSIS=""
_ROOT_HOME="$(getent passwd root | cut -d: -f6 || true)"
_SVC_HOME="$(getent passwd "${NEO_USER:-neo}" | cut -d: -f6 || true)"
for d in "$HOME/.cache/electron-builder/nsis" \
         ${_ROOT_HOME:+"$_ROOT_HOME/.cache/electron-builder/nsis"} \
         ${_SVC_HOME:+"$_SVC_HOME/.cache/electron-builder/nsis"}; do
  [ -d "$d" ] || continue
  cand=$(ls -d "$d"/nsis-*/linux/makensis 2>/dev/null | sort -V | tail -1 || true)
  if [ -n "$cand" ] && [ -x "$cand" ]; then MAKENSIS="$cand"; break; fi
done
# The installer's HKCU\Software\<vendor>\Neo key names the publishing org.
# It is org data (org_config org_name), not a literal in installer.nsi; an
# instance with no org_name gets the product's own name. Changing it on an
# existing deployment only orphans the old InstallDir hint, so it is read from
# the same setting every publish. NEO_DESKTOP_REG_VENDOR overrides: a build
# from a git-archive copy (neo.release.desktop_local) has no venv to read it.
REG_VENDOR="${NEO_DESKTOP_REG_VENDOR:-$(cd "$REPO" && "$REPO/.venv/bin/python" -c \
  'import re; from neo.core import org_config; n = org_config.get("org_name") or ""; print(re.sub(r"[^A-Za-z0-9 ._-]", "", n).strip())' \
  2>/dev/null || true)}"
REG_VENDOR="${REG_VENDOR:-Neo}"
if [ "$NEUTRAL" = 1 ]; then REG_VENDOR="Neo"; fi
# Only a server that shipped the pre-0.7.0 app may close a running Echo.exe:
# on anyone else's PC that name belongs to some other program.
NSIS_LEGACY=()
if [ "$LEGACY_ECHO" = 1 ]; then NSIS_LEGACY=(-DLEGACY_ECHO); fi
if [ -n "$MAKENSIS" ]; then
  echo "Building Neo-Setup-$VER.exe with $MAKENSIS…"
  NSISDIR=$(dirname "$(dirname "$MAKENSIS")") "$MAKENSIS" -NOCONFIG -V2 \
    -DVERSION="$VER" \
    -DSRCDIR="$DESK/dist-pack/Neo-win32-x64" \
    -DOUTFILE="$DESK/dist-pack/Neo-Setup-$VER.exe" \
    -DICONFILE="$DESK/build/icon.ico" \
    -DREG_VENDOR="$REG_VENDOR" \
    "${NSIS_LEGACY[@]+"${NSIS_LEGACY[@]}"}" \
    "$DESK/installer.nsi"
else
  echo "WARN: makensis not found — skipping the .exe installer (tgz + install.ps1 still published)." >&2
fi

mkdir -p "$OUT"
for N in "${ARCHIVE_NAMES[@]}"; do
  cp "dist-pack/$N-$VER-arm64.tgz" "dist-pack/$N-$VER-x64.tgz" \
     "dist-pack/$N-$VER-win-x64.tgz" "$OUT/"
  # First-install aliases: install.sh / install.ps1 fetch the Neo-* ones; the
  # Echo-* ones serve install commands pasted before 0.7.0 (Echo-shaped).
  cp "dist-pack/$N-$VER-arm64.tgz" "$OUT/$N-mac-AppleSilicon.tgz"
  cp "dist-pack/$N-$VER-x64.tgz" "$OUT/$N-mac-Intel.tgz"
  cp "dist-pack/$N-$VER-win-x64.tgz" "$OUT/$N-windows-x64.tgz"
done
# The browser download for macOS: a signed Neo.app in a zip (Finder opens it
# with a double-click). desktop-build.json tells the web app what it has and
# whether to show the Gatekeeper "Open Anyway" steps (off once notarized).
# Removed stale zips first: a build that could not sign must not leave an
# older signed zip next to a newer .tgz.
rm -f "$OUT/Neo-mac-AppleSilicon.zip" "$OUT/Neo-mac-Intel.zip"
for Z in "${MAC_ZIP_ARGS[@]+"${MAC_ZIP_ARGS[@]}"}"; do
  case "$Z" in *=*) cp "dist-pack/${Z#*=}" "$OUT/" ;; esac
done
NOTARIZED_ARG=()
[ "$NOTARIZE" = 1 ] && NOTARIZED_ARG=(--notarized)
"${SIGN_PY[@]}" build-info --version "$VER" --signed "$SIGN_MODE" \
  "${NOTARIZED_ARG[@]+"${NOTARIZED_ARG[@]}"}" "${MAC_ZIP_ARGS[@]+"${MAC_ZIP_ARGS[@]}"}" \
  --out "$OUT/desktop-build.json" >/dev/null
if [ -f "dist-pack/Neo-Setup-$VER.exe" ]; then
  cp "dist-pack/Neo-Setup-$VER.exe" "$OUT/Neo-Setup-$VER.exe"
  # Stable download links for the web app / anyone sharing them
  # (Echo-Setup.exe is the pre-0.7.0 name of the same link).
  cp "dist-pack/Neo-Setup-$VER.exe" "$OUT/Neo-Setup.exe"
  if [ "$LEGACY_ECHO" = 1 ]; then
    cp "dist-pack/Neo-Setup-$VER.exe" "$OUT/Echo-Setup.exe"
  fi
fi

# Each platform section carries its OWN version. The top-level one is kept
# for apps older than 0.6.4 (they only know that field) and means "what was
# published last" — which is exactly why it must not be the only thing a
# client reads: once, a hand-written Windows-only manifest bumped it
# to 0.6.3 with the mac section deleted, and every Mac then believed 0.6.3
# was available with no mac asset in existence. Publishing ONE platform?
# Edit that section only and leave the other pointing at its last real
# build; never write a version whose asset you did not publish.
# The plain arm64/x64/win keys are what 0.6.x updaters read, so with the
# legacy aliases on they name the Echo-shaped archives; "neo" is read by 0.7.0+
# updaters (updater.assetUrlFor). The module also verifies every asset the
# manifest names exists in $OUT (a manifest naming a file we did not publish is
# the failure above in its other form: a dead Install button).
"${MANIFEST_PY[@]}" write --version "$VER" --out "$OUT" --legacy "$LEGACY_ECHO"

# Pin every archive's sha256 + size: 0.9+ apps refuse an
# archive the manifest does not pin, before tar ever runs. Walks whatever the
# manifest module just wrote (asset_urls), so the pins cover exactly the
# archives the manifest names in EITHER legacy mode (Echo-* plain keys + Neo-*
# "neo" keys when legacy is on; Neo-* only when off). Must run before signing:
# the signature covers these bytes.
PYTHONPATH="$REPO" python3 - "$OUT/manifest.json" "$OUT" <<'PYV'
import hashlib, json, pathlib, sys
from neo.release.desktop_manifest import asset_urls
mf, out = pathlib.Path(sys.argv[1]), pathlib.Path(sys.argv[2])
data = json.loads(mf.read_text())
files = {}
for u in asset_urls(data):
    name = pathlib.Path(u).name
    blob = (out / name).read_bytes()
    files[name] = {"sha256": hashlib.sha256(blob).hexdigest(), "size": len(blob)}
data["files"] = files
mf.write_text(json.dumps(data, indent=2) + "\n")
print("manifest assets pinned (%d files)" % len(files))
PYV

# ---- Sign the manifest -------------------------------------------------------
# Signs the manifest's exact bytes (ed25519) when the publisher holds the key.
# The key must live OFF this server: a signature made here proves nothing to
# an attacker who can already write $NEO_DATA/static/desktop/. The way to keep it
# off: build only, sign manifest.json elsewhere, then hand the signature to
# neo.release.desktop_publish, which checks it and publishes.
rm -f "$OUT/manifest.json.sig"
if [ "$PINNED" != 0 ]; then
  "${MANIFEST_PY[@]}" add-keys --desk "$DESK" --out "$OUT" >/dev/null
fi
if [ -n "${NEO_DESKTOP_SIGNING_KEY:-}" ]; then
  openssl pkeyutl -sign -inkey "$NEO_DESKTOP_SIGNING_KEY" -rawin \
    -in "$OUT/manifest.json" | base64 -w0 > "$OUT/manifest.json.sig"
  if [ "$PINNED" != 0 ]; then
    SIG_OK=0
    for K in update_pubkey.pem update_pubkey_spare.pem; do
      [ -s "$DESK/$K" ] || continue
      if openssl pkeyutl -verify -pubin -inkey "$DESK/$K" -rawin -in "$OUT/manifest.json" \
           -sigfile <(base64 -d "$OUT/manifest.json.sig") >/dev/null 2>&1; then SIG_OK=1; fi
    done
    if [ "$SIG_OK" != 1 ]; then
      rm -f "$OUT/manifest.json.sig"
      echo "publish_desktop: REFUSED, NEO_DESKTOP_SIGNING_KEY matches no pinned update key" >&2
      exit 1
    fi
  fi
  echo "manifest signed"
elif [ "$PINNED" != 0 ]; then
  echo "built, not signed: sign $OUT/manifest.json elsewhere, then run" \
       "python3 -m neo.release.desktop_publish publish --build $OUT --sig FILE"
fi
# ---- end sign ----------------------------------------------------------------

# Keep only the two newest VERSIONED tgz per target. The <name>-[0-9]* glob
# skips the aliases (*-mac-*, *-windows-x64.tgz) by construction.
# `|| true` on each: with pipefail, a glob that matches nothing (no .exe on a
# host without makensis) made ls fail and the WHOLE publish exit 2 after
# everything was written, which fails a release cut.
for N in "${ARCHIVE_NAMES[@]}"; do
  { ls -t "$OUT"/$N-[0-9]*-arm64.tgz 2>/dev/null || true; } | tail -n +3 | xargs -r rm -f
  { ls -t "$OUT"/$N-[0-9]*-x64.tgz 2>/dev/null || true; } | { grep -v -- '-win-x64' || true; } | tail -n +3 | xargs -r rm -f
  { ls -t "$OUT"/$N-[0-9]*-win-x64.tgz 2>/dev/null || true; } | tail -n +3 | xargs -r rm -f
  { ls -t "$OUT"/$N-Setup-[0-9]*.exe 2>/dev/null || true; } | tail -n +3 | xargs -r rm -f
done

echo "published v$VER:"
ls -la "$OUT"
