#!/usr/bin/env bash
# Build the Neo iOS shell for the SIMULATOR on a Mac, install it, launch it and
# screenshot it. No signing, no Apple account, no portal: this is the proof
# that the generated project builds (Apple milestone 1).
#
#   cd web && NEO_PUBLIC_BASE_URL=https://<your Neo host> bash scripts/ios-sim-build.sh [out.png]
#
# SIM_DEVICE picks the simulator by name (default: the first available iPhone).
set -euo pipefail
cd "$(dirname "$0")/.."
OUT="${1:-$PWD/ios-sim.png}"

npm ci --no-audit --no-fund
npx vite build
[ -d ios ] || npx cap add ios
npx cap sync ios
bash scripts/ios-configure.sh

BUNDLE_ID="${BUNDLE_ID:-$(sed -n "s/^export const NEO_IOS_BUNDLE_ID = '\([^']*\)'.*/\1/p" capacitor.config.ts)}"
UDID=$(xcrun simctl list devices available -j | python3 -c "
import json, os, sys
want = os.environ.get('SIM_DEVICE', '')
devs = [d for rt, ds in json.load(sys.stdin)['devices'].items() if 'iOS' in rt for d in ds]
pick = [d for d in devs if d['name'] == want] or [d for d in devs if d['name'].startswith('iPhone')]
print(pick[-1]['udid'] if pick else '')")
[ -n "$UDID" ] || { echo "No available iPhone simulator" >&2; exit 1; }

DERIVED="$PWD/ios/build-sim"
xcodebuild -workspace ios/App/App.xcworkspace -scheme App -configuration Debug \
  -destination "id=$UDID" -derivedDataPath "$DERIVED" CODE_SIGNING_ALLOWED=NO build | tail -n 5

APPDIR="$DERIVED/Build/Products/Debug-iphonesimulator/App.app"
xcrun simctl boot "$UDID" 2>/dev/null || true
xcrun simctl bootstatus "$UDID" -b >/dev/null
xcrun simctl install "$UDID" "$APPDIR"
xcrun simctl launch "$UDID" "$BUNDLE_ID"
sleep "${SIM_SETTLE_SECS:-12}"
xcrun simctl io "$UDID" screenshot "$OUT"
echo "SCREENSHOT $OUT"
