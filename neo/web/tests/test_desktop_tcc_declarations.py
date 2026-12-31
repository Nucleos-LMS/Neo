"""The Mac bundle DECLARES the Apple Events permission, or it can never be granted.

The iMessage relay sends through Messages.app with osascript — an Apple
Event. macOS gates that behind Automation (TCC), and the gate has a
precondition most people miss: if the sending app's Info.plist has no
``NSAppleEventsUsageDescription``, macOS does not prompt and then deny. It
denies with -1743 and NEVER SHOWS THE CONSENT DIALOG AT ALL. The user is
never offered the choice, so no amount of clicking in System Settings fixes
it. Echo.app shipped through 0.6.5 with no such key.

The second trap is that we have TWO Mac builders and they do not read the
same config. ``tools/publish_desktop.sh`` — the one that actually ships —
uses @electron/packager, which takes ``--extend-info <plist path>``.
``npm run dist:mac`` uses electron-builder, which reads
``build.mac.extendInfo`` out of package.json. Putting the key in only one
of them produces a build that looks configured and ships without it.

There is deliberately no assertion about Full Disk Access: FDA is not
requestable and has no usage-description key. It stays a manual grant.
"""
from __future__ import annotations

import json
import plistlib
from pathlib import Path

REPO = Path(__file__).resolve().parents[3]
PLIST = REPO / "desktop" / "Info.extend.plist"
PKG_JSON = REPO / "desktop" / "package.json"
PUBLISH_SH = REPO / "tools" / "publish_desktop.sh"

AE_KEY = "NSAppleEventsUsageDescription"


def _plist() -> dict:
    with PLIST.open("rb") as fh:
        return plistlib.load(fh)


def test_extend_plist_declares_apple_events_with_real_prose():
    """The key exists, and its value is a sentence a human will read."""
    assert PLIST.exists(), f"{PLIST} is missing — nothing to merge into Info.plist"
    reason = _plist().get(AE_KEY)
    assert isinstance(reason, str), f"{AE_KEY} must be a string, got {reason!r}"
    # macOS shows this verbatim in the consent dialog. A placeholder there is
    # a scary, meaningless prompt about reading someone's texts.
    assert len(reason.strip()) >= 20, f"{AE_KEY} is too terse to be useful: {reason!r}"
    assert "Messages" in reason, "the prose should name what Echo is reaching into"


def test_extend_plist_does_not_claim_full_disk_access():
    """FDA has no plist key. A made-up one would look like it works."""
    bogus = [k for k in _plist() if "FullDisk" in k or "AllFiles" in k]
    assert not bogus, (
        f"{bogus} are not real TCC keys — Full Disk Access cannot be requested "
        "by an app and must stay a manual grant"
    )


def test_publish_script_passes_extend_info_on_the_darwin_build():
    """The builder that actually ships has to be told about the plist."""
    # The invocation is wrapped over several lines with trailing backslashes;
    # scanning raw lines would miss a flag that sits on a continuation (and
    # that near-miss is exactly how this test first passed for no reason).
    body = PUBLISH_SH.read_text().replace("\\\n", " ")
    darwin = [
        ln for ln in body.splitlines()
        if "electron/packager" in ln and "--platform=darwin" in ln
    ]
    assert darwin, "no @electron/packager darwin invocation found in publish_desktop.sh"
    for line in darwin:
        assert "--extend-info=Info.extend.plist" in line, (
            "the darwin package step does not merge the TCC plist, so the "
            f"shipped bundle will lack {AE_KEY}: {line.strip()}"
        )


def test_both_mac_builders_declare_the_same_reason():
    """electron-builder reads package.json, packager reads the plist file."""
    pkg = json.loads(PKG_JSON.read_text())
    eb = (pkg.get("build", {}).get("mac", {}).get("extendInfo") or {})
    assert AE_KEY in eb, (
        f"build.mac.extendInfo lacks {AE_KEY} — `npm run dist:mac` would "
        "produce a bundle that cannot ever be granted Automation"
    )
    assert eb[AE_KEY] == _plist()[AE_KEY], (
        "the two Mac builders would ship different consent prose; keep "
        f"{PKG_JSON.name} and {PLIST.name} in sync"
    )


def test_version_was_bumped_past_the_build_that_lacked_the_key():
    """0.6.5 and earlier cannot send. An update is the only way to fix it."""
    version = json.loads(PKG_JSON.read_text())["version"]
    parts = tuple(int(p) for p in version.split(".")[:3])
    assert parts > (0, 6, 5), (
        f"desktop version {version} does not supersede 0.6.5, the last build "
        f"shipped without {AE_KEY}"
    )
