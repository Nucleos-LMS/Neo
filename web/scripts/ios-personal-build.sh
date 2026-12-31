#!/usr/bin/env bash
# First iOS build of the Neo native shell on a Mac, signed with a FREE
# Personal Team (any Apple Account in Xcode, no Developer Program membership).
#
#   cd web && NEO_PUBLIC_BASE_URL=https://<your Neo host> bash scripts/ios-personal-build.sh
#
# What a Personal Team build can and can't do:
#   - runs on YOUR devices only, and the signature expires after 7 days
#     (re-run from Xcode to renew); no TestFlight, no push notifications.
#   - background audio + the mic work, which is all the ducking test needs.
# The paid/TestFlight path is the cloud build (CLOUDBUILD.md, codemagic.yaml).
#
# BUNDLE_ID deliberately differs from the store id (com.example.neo): an App ID
# a personal team registers is held by that team, and would block the company
# team from registering the same id later.
set -euo pipefail
cd "$(dirname "$0")/.."

: "${NEO_PUBLIC_BASE_URL:?set NEO_PUBLIC_BASE_URL to the Neo web origin, e.g. https://neo.example.com}"
BUNDLE_ID="${BUNDLE_ID:-com.example.neo.personal}"

need() { command -v "$1" >/dev/null 2>&1 || { echo "Missing: $1. $2" >&2; exit 1; }; }
need xcodebuild "Install Xcode from the App Store, open it once, then: sudo xcode-select -s /Applications/Xcode.app"
need pod "Install CocoaPods: brew install cocoapods  (or: sudo gem install cocoapods)"
need node "Install Node 20: brew install node@20"

npm ci
# Plain vite build: the shell loads the live site; dist/ is only the fallback.
npx vite build
[ -d ios ] || npx cap add ios
npx cap sync ios

BUNDLE_ID="$BUNDLE_ID" bash scripts/ios-configure.sh

cat <<MSG

Project ready (bundle id ${BUNDLE_ID}). Opening Xcode. In Xcode:
  1. Settings > Accounts > + > Apple Account: sign in.
  2. Select the App target > Signing & Capabilities > Team: "<your name> (Personal Team)".
  3. Plug in the iPhone, pick it as the run destination, press Run.
  4. First run only, on the iPhone: Settings > Privacy & Security > Developer Mode > On
     (restarts), then Settings > General > VPN & Device Management > trust the developer.
MSG
open ios/App/App.xcworkspace
