#!/usr/bin/env bash
# Apply Neo's native settings to the GENERATED ios/ project (it is never
# committed; `npx cap add ios` recreates it each build). Run after
# `npx cap sync ios`. One script, used by every iOS build path: codemagic.yaml,
# scripts/ios-personal-build.sh and scripts/ios-sim-build.sh.
#
#   BUNDLE_ID=com.example.neo bash scripts/ios-configure.sh
#
# What it sets (Apple milestone 1):
#   - bundle id (default: the appId in capacitor.config.ts) + display name Neo;
#   - NSMicrophoneUsageDescription, for hands-free voice;
#   - NSCameraUsageDescription + NSPhotoLibraryUsageDescription (composer photo
#     attach) and ITSAppUsesNonExemptEncryption=false;
#   - UIBackgroundModes audio, so hands-free (NeoAudioSession) keeps running
#     with the screen locked or the app in the background;
#   - the AppIcon set from ios-assets/ (a trace of the designed robot:
#     the approved icon v2 master, see scripts/ios-icon.py, never redrawn);
#   - APNs, ONLY when NEO_IOS_PUSH=1: the aps-environment entitlement, the
#     remote-notification background mode and the AppDelegate token hooks
#     @capacitor/push-notifications needs. Off by default: no APNs key exists
#     yet, and an aps-environment entitlement makes signing demand a Push
#     capability on the App ID.
set -euo pipefail
cd "$(dirname "$0")/.."

APP=ios/App/App
PLIST="$APP/Info.plist"
PBX=ios/App/App.xcodeproj/project.pbxproj
[ -f "$PLIST" ] && [ -f "$PBX" ] || { echo "No generated iOS project: run npx cap add ios && npx cap sync ios first" >&2; exit 1; }

DEFAULT_ID=$(sed -n "s/^export const NEO_IOS_BUNDLE_ID = '\([^']*\)'.*/\1/p" capacitor.config.ts)
BUNDLE_ID="${BUNDLE_ID:-$DEFAULT_ID}"
[ -n "$BUNDLE_ID" ] || { echo "No bundle id (capacitor.config.ts NEO_IOS_BUNDLE_ID)" >&2; exit 1; }
APS_ENV="${NEO_IOS_APS_ENV:-development}"

pb() { /usr/libexec/PlistBuddy -c "$1" "$2" >/dev/null 2>&1 || true; }

pb "Set :CFBundleIdentifier \$(PRODUCT_BUNDLE_IDENTIFIER)" "$PLIST"
pb "Delete :CFBundleDisplayName" "$PLIST"
pb "Add :CFBundleDisplayName string Neo" "$PLIST"
pb "Delete :NSMicrophoneUsageDescription" "$PLIST"
pb "Add :NSMicrophoneUsageDescription string Neo listens while hands-free is on so you can talk to it." "$PLIST"
# App Store readiness. Camera + photo library: the composer's
# <input type="file"> offers "Take Photo" / "Photo Library" in WKWebView, and
# tapping either without its usage string CRASHES the app (a 2.1 rejection).
pb "Delete :NSCameraUsageDescription" "$PLIST"
pb "Add :NSCameraUsageDescription string Neo uses the camera when you take a photo to attach to a message." "$PLIST"
pb "Delete :NSPhotoLibraryUsageDescription" "$PLIST"
pb "Add :NSPhotoLibraryUsageDescription string Neo opens your photo library when you choose a photo to attach to a message." "$PLIST"
# HTTPS only, which is exempt: without this key every build waits in
# "Missing Compliance" in App Store Connect until someone clicks through.
pb "Delete :ITSAppUsesNonExemptEncryption" "$PLIST"
pb "Add :ITSAppUsesNonExemptEncryption bool false" "$PLIST"
pb "Delete :UIBackgroundModes" "$PLIST"
pb "Add :UIBackgroundModes array" "$PLIST"
pb "Add :UIBackgroundModes:0 string audio" "$PLIST"
sed -i '' "s/PRODUCT_BUNDLE_IDENTIFIER = [^;]*;/PRODUCT_BUNDLE_IDENTIFIER = $BUNDLE_ID;/g" "$PBX"

# UIScene lifecycle. iOS 27 terminates an app that has not adopted it
# (EXC_BREAKPOINT in _UIApplicationEvaluateRuntimeIssueForNoSceneLifecycleAdoption,
# seen on the simulator) and Capacitor 6's template predates it. The
# scene manifest names Main.storyboard so UIKit still builds the window around
# CAPBridgeViewController; the delegate forwards deep links to Capacitor.
SM=":UIApplicationSceneManifest"
SC="$SM:UISceneConfigurations:UIWindowSceneSessionRoleApplication:0"
pb "Delete $SM" "$PLIST"
pb "Add $SM dict" "$PLIST"
pb "Add $SM:UIApplicationSupportsMultipleScenes bool false" "$PLIST"
pb "Add $SM:UISceneConfigurations dict" "$PLIST"
pb "Add $SM:UISceneConfigurations:UIWindowSceneSessionRoleApplication array" "$PLIST"
pb "Add $SC dict" "$PLIST"
pb "Add $SC:UISceneConfigurationName string Default" "$PLIST"
pb "Add $SC:UISceneDelegateClassName string \$(PRODUCT_MODULE_NAME).SceneDelegate" "$PLIST"
pb "Add $SC:UISceneStoryboardFile string Main" "$PLIST"
DELEGATE="$APP/AppDelegate.swift"
if ! grep -q "class SceneDelegate" "$DELEGATE"; then
  cat >> "$DELEGATE" <<'SWIFT'

// NEO_SCENE (ios-configure.sh): iOS 27 requires the UIScene lifecycle.
class SceneDelegate: UIResponder, UIWindowSceneDelegate {
    var window: UIWindow?
    func scene(_ scene: UIScene, openURLContexts URLContexts: Set<UIOpenURLContext>) {
        for ctx in URLContexts {
            _ = ApplicationDelegateProxy.shared.application(UIApplication.shared, open: ctx.url, options: [:])
        }
    }
}
SWIFT
fi

# Minimum iOS. Capacitor 6's template says 13.0; Xcode 27 builds nothing below
# 15.0 ("supported deployment target versions is 15.0 to ..."), for the app
# AND for every pod, so lift both and re-run pod install so Pods.xcodeproj
# picks it up. NEO_IOS_MIN overrides.
IOS_MIN="${NEO_IOS_MIN:-15.0}"
sed -i '' "s/IPHONEOS_DEPLOYMENT_TARGET = [0-9.]*;/IPHONEOS_DEPLOYMENT_TARGET = $IOS_MIN;/g" "$PBX"
PODFILE=ios/App/Podfile
if [ -f "$PODFILE" ]; then
  sed -i '' "s/^platform :ios, '[0-9.]*'/platform :ios, '$IOS_MIN'/" "$PODFILE"
  # perl, not BSD sed: the hook has to land as real lines after the assert.
  if ! grep -q "NEO_IOS_MIN" "$PODFILE"; then
    IOS_MIN="$IOS_MIN" perl -0pi -e 's/^(\s*)assertDeploymentTarget\(installer\)\n/$&$1# NEO_IOS_MIN: every pod builds at the app minimum iOS\n$1installer.pods_project.targets.each { |t| t.build_configurations.each { |c| c.build_settings["IPHONEOS_DEPLOYMENT_TARGET"] = "$ENV{IOS_MIN}" } }\n/m' "$PODFILE"
  fi
  (cd ios/App && pod install >/dev/null)
fi

ICONSET="$APP/Assets.xcassets/AppIcon.appiconset"
rm -rf "$ICONSET"
mkdir -p "$ICONSET"
cp ios-assets/AppIcon.appiconset/* "$ICONSET/"

if [ "${NEO_IOS_PUSH:-0}" = "1" ]; then
  pb "Add :UIBackgroundModes:1 string remote-notification" "$PLIST"
  ENT="$APP/App.entitlements"
  cat > "$ENT" <<PL
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
	<key>aps-environment</key>
	<string>$APS_ENV</string>
</dict>
</plist>
PL
  grep -q "CODE_SIGN_ENTITLEMENTS" "$PBX" || \
    sed -i '' "s|PRODUCT_BUNDLE_IDENTIFIER = $BUNDLE_ID;|PRODUCT_BUNDLE_IDENTIFIER = $BUNDLE_ID; CODE_SIGN_ENTITLEMENTS = App/App.entitlements;|g" "$PBX"
  DELEGATE="$APP/AppDelegate.swift"
  if ! grep -q capacitorDidRegisterForRemoteNotifications "$DELEGATE"; then
    python3 - "$DELEGATE" <<'PY'
import sys
p = sys.argv[1]
s = open(p).read()
hooks = '''
    func application(_ application: UIApplication, didRegisterForRemoteNotificationsWithDeviceToken deviceToken: Data) {
        NotificationCenter.default.post(name: .capacitorDidRegisterForRemoteNotifications, object: deviceToken)
    }

    func application(_ application: UIApplication, didFailToRegisterForRemoteNotificationsWithError error: Error) {
        NotificationCenter.default.post(name: .capacitorDidFailToRegisterForRemoteNotifications, object: error)
    }
'''
i = s.rstrip().rfind('}')
open(p, 'w').write(s[:i] + hooks + s[i:])
PY
  fi
  echo "APNs: ON (aps-environment=$APS_ENV)"
else
  echo "APNs: off (set NEO_IOS_PUSH=1 once an APNs key exists)"
fi
echo "Configured $BUNDLE_ID (Neo): mic, camera, photos, export compliance, background audio, robot AppIcon"
