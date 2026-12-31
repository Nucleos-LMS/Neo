"""The desktop app's setup self-check (desktop/setup_check.js, 0.8.2).

Avery: a fresh install of Neo should tell its user what is missing
and how to fix it. The Mac half of that is setup_check.js: it reports the
macOS grants (Accessibility, Full Disk Access, Screen Recording, Automation ->
Messages), the login item and old copies, and it rides the presence beat.

Every grant it reports fails SILENTLY when missing, so the probe must be
honest — and because it runs on every 30s beat, it must never raise a macOS
permission prompt and never throw. These drive the REAL module under node with
a fake Mac.
"""
from __future__ import annotations

import json
import shutil
import subprocess
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[3]
DESKTOP = REPO / "desktop"
MOD = DESKTOP / "setup_check.js"

pytestmark = pytest.mark.skipif(
    shutil.which("node") is None or not MOD.exists(),
    reason="node (or desktop/setup_check.js) not available",
)

HARNESS = r"""
const sc = require('./setup_check');
const fx = JSON.parse(process.argv[1]);
const calls = [];
let t = 1000;
const env = {
  platform: fx.platform || 'darwin',
  home: '/Users/pat',
  appName: fx.appName || 'Neo',
  config: fx.config || {},
  now: () => t,
  isTrustedAccessibilityClient: (prompt) => {
    calls.push(['ax', prompt]);
    if (fx.axThrows) throw new Error('boom');
    return !!fx.ax;
  },
  getMediaAccessStatus: (m) => { calls.push(['media', m]); return fx.screen; },
  getLoginItemSettings: () => ({ openAtLogin: !!fx.login }),
  readProbe: (p) => {
    calls.push(['read', p]);
    if (fx.fdaErr) { const e = new Error(fx.fdaErr); e.code = fx.fdaErr; throw e; }
  },
  automationMessages: () => fx.automation || null,
  countOldCopies: async () => fx.oldCopies || 0,
};
(async () => {
  const c = new sc.SetupCheck(env);
  const first = c.get();
  await new Promise((r) => setImmediate(r));
  t += (fx.advanceMs || 0);
  const second = c.get();
  console.log(JSON.stringify({
    first, second, calls,
    list: sc.checklist(second), missing: sc.missingCount(second),
    ensure: sc.shouldEnsureLoginItem(fx.config || {}),
    panes: sc.PANES, bogusPane: sc.paneFor('constructor'),
  }));
})().catch((e) => { console.error(e && e.stack || e); process.exit(1); });
"""


def run(**fx) -> dict:
    p = subprocess.run(["node", "-e", HARNESS, json.dumps(fx)], cwd=str(DESKTOP),
                       capture_output=True, text=True, timeout=60)
    assert p.returncode == 0, p.stderr
    return json.loads(p.stdout.strip().splitlines()[-1])


def test_a_fresh_mac_reports_each_missing_grant():
    out = run(ax=False, screen="denied", fdaErr="EPERM", login=False)
    s = out["second"]
    assert s["accessibility"] is False
    assert s["screen"] == "denied"
    assert s["full_disk"] == "denied", "EPERM on chat.db is the TCC denial"
    assert s["automation_messages"] == "unknown", "no send yet = can't tell"
    assert s["login_item"] is False
    assert s["app_name"] == "Neo"
    keys = {i["key"]: i["ok"] for i in out["list"]}
    assert keys == {"accessibility": False, "full_disk": False, "screen": False,
                    "automation_messages": None, "login_item": False}
    assert out["missing"] == 4


def test_the_beat_never_raises_a_permission_prompt():
    """isTrustedAccessibilityClient(true) pops the Accessibility dialog. On a
    30s beat that would be a dialog every 30 seconds."""
    out = run(ax=True, screen="granted")
    assert ["ax", False] in out["calls"]
    assert ["ax", True] not in out["calls"]


def test_tcc_probes_are_cached_then_refreshed():
    cached = run(ax=True, screen="granted", advanceMs=10_000)
    assert sum(1 for c in cached["calls"] if c[0] == "ax") == 1
    stale = run(ax=True, screen="granted", advanceMs=61_000)
    assert sum(1 for c in stale["calls"] if c[0] == "ax") == 2


def test_full_disk_missing_messages_db_is_unknown_not_denied():
    out = run(ax=True, screen="granted", fdaErr="ENOENT")
    assert out["second"]["full_disk"] == "unknown"
    out = run(ax=True, screen="granted")
    assert out["second"]["full_disk"] == "granted"


def test_automation_comes_from_send_evidence_and_old_copies_count():
    out = run(ax=True, screen="granted", automation="denied", oldCopies=2,
              login=True)
    assert out["second"]["automation_messages"] == "denied"
    assert out["second"]["old_copies"] == 2
    assert out["missing"] == 2, "automation denied + old copies"


def test_a_throwing_probe_never_costs_the_beat():
    out = run(axThrows=True, screen="weird-value")
    assert out["second"]["accessibility"] is None
    assert out["second"]["screen"] == "unknown"


def test_non_mac_reports_nulls_and_lists_nothing_mac_only():
    out = run(platform="win32", login=True)
    s = out["second"]
    for k in ("accessibility", "screen", "full_disk", "automation_messages", "old_copies"):
        assert s[k] is None, k
    assert not any(c[0] in ("ax", "media", "read") for c in out["calls"]), (
        "no macOS probe may run off darwin"
    )
    assert [i["key"] for i in out["list"]] == ["login_item"]


def test_open_at_login_respects_the_persons_choice():
    assert run(config={"secret": "s"})["ensure"] is True
    assert run(config={"secret": "s", "openAtLoginDisabled": True})["ensure"] is False
    assert run(config={})["ensure"] is False, "unpaired: nothing to keep running"
    out = run(config={"openAtLoginDisabled": True}, login=False)
    assert out["second"]["login_item_disabled"] is True


def test_panes_are_the_exact_system_settings_urls():
    out = run()
    p = out["panes"]
    base = "x-apple.systempreferences:com.apple.preference.security?"
    assert p["accessibility"] == base + "Privacy_Accessibility"
    assert p["full_disk"] == base + "Privacy_AllFiles"
    assert p["screen"] == base + "Privacy_ScreenCapture"
    assert p["automation_messages"] == base + "Privacy_Automation"
    assert out["bogusPane"] is None, "only fixed URLs ever reach openExternal"


def test_setup_check_ships_in_the_app_bundle():
    pkg = json.loads((DESKTOP / "package.json").read_text())
    assert "setup_check.js" in pkg["build"]["files"]
    main = (DESKTOP / "main.js").read_text()
    assert "require('./setup_check')" in main
    bridge = (DESKTOP / "bridge.js").read_text()
    assert "setup: this._safeSetup()" in bridge


# ---- Open at login is the person's setting ----
# "I should only do it if the setting for the user is set to launch
# automatically. A user turns it off, don't do it."

DECIDE = r"""
const sc = require('./setup_check');
const [cfg, current, opts] = JSON.parse(process.argv[1]);
console.log(JSON.stringify(sc.loginItemDecision(cfg, current, opts)));
"""


def decide(cfg, current, **opts):
    p = subprocess.run(["node", "-e", DECIDE, json.dumps([cfg, current, opts])],
                       cwd=str(DESKTOP), capture_output=True, text=True, timeout=60)
    assert p.returncode == 0, p.stderr
    return json.loads(p.stdout)


def _apply(cfg, d):
    out = dict(cfg)
    out.update(d["save"])
    return out


def test_off_in_system_settings_stays_off_across_relaunch_and_update():
    cfg = {"secret": "s"}
    # First launch after pairing: turn it on.
    d = decide(cfg, False, phase="launch", version="0.8.4")
    assert d["set"] is True
    cfg = _apply(cfg, d)
    # Running: still on.
    cfg = _apply(cfg, decide(cfg, True, phase="beat", version="0.8.4"))
    # Person switches Neo off in System Settings > Login Items; next beat sees it.
    d = decide(cfg, False, phase="beat", version="0.8.4")
    assert d["set"] is None
    assert d["save"]["openAtLoginDisabled"] is True
    cfg = _apply(cfg, d)
    # Relaunch, an update, even the Echo->Neo rename: never turned back on.
    for kw in ({"version": "0.8.4"}, {"version": "0.8.5"}, {"version": "0.8.5", "renamed": True}):
        d = decide(cfg, False, phase="launch", **kw)
        assert d["set"] is None, kw


def test_off_noticed_at_launch_when_no_beat_caught_it():
    cfg = {"secret": "s", "openAtLoginSeenOn": True, "openAtLoginVersion": "0.8.4"}
    d = decide(cfg, False, phase="launch", version="0.8.4")
    assert d["set"] is None and d["save"]["openAtLoginDisabled"] is True


def test_update_or_rename_that_drops_the_item_restores_it():
    cfg = {"secret": "s", "openAtLoginSeenOn": True, "openAtLoginVersion": "0.8.3"}
    assert decide(cfg, False, phase="launch", version="0.8.4")["set"] is True
    cfg2 = dict(cfg, openAtLoginVersion="0.8.4")
    assert decide(cfg2, False, phase="launch", version="0.8.4", renamed=True)["set"] is True


def test_a_beat_never_turns_it_on():
    cfg = {"secret": "s"}
    assert decide(cfg, False, phase="beat", version="0.8.4")["set"] is None
    assert decide(dict(cfg, openAtLoginVersion="old"), False, phase="beat",
                  version="0.8.4")["set"] is None


def test_neo_setting_off_is_respected_and_turning_on_in_macos_counts():
    cfg = {"secret": "s", "openAtLoginDisabled": True}
    assert decide(cfg, False, phase="launch", version="0.8.4")["set"] is None
    assert decide(cfg, False, phase="launch", version="0.8.4", renamed=True)["set"] is None
    d = decide(cfg, True, phase="beat", version="0.8.4")
    assert d["save"]["openAtLoginDisabled"] is False


def test_unpaired_or_unknown_state_does_nothing():
    assert decide({}, False, phase="launch", version="0.8.4") == {"set": None, "save": {}}
    assert decide({"secret": "s"}, None, phase="launch", version="0.8.4") == {"set": None, "save": {}}


def test_main_never_sets_the_login_item_outside_the_decision():
    src = (DESKTOP / "main.js").read_text()
    # Only two writers: the decision (syncLoginItem) and the person's own
    # toggle (setOpenAtLogin). The rename and pairing paths used to force it on.
    assert src.count("app.setLoginItemSettings(") == 2
    assert "openAtLogin" in (DESKTOP / "settings.html").read_text()


# ---- 0.8.4: a click ASKS macOS, so Neo appears in the list (Avery:
# "Open Settings" landed on Accessibility / Screen Recording lists with no Neo
# in them and nothing to switch on).

GRANT = r"""
const sc = require('./setup_check');
const fx = JSON.parse(process.argv[1]);
const calls = [];
const env = {
  platform: 'darwin', home: '/Users/pat',
  isTrustedAccessibilityClient: (p) => { calls.push(['ax', p]); return !!fx.ax; },
  getMediaAccessStatus: () => fx.screen || 'not-determined',
  readProbe: () => { if (!fx.fda) { const e = new Error('x'); e.code = 'EPERM'; throw e; } },
  requestScreen: async () => { calls.push(['screen']); },
  pokeMessages: async () => { calls.push(['poke']); return !!fx.poke; },
  revealApp: () => calls.push(['reveal']),
  setLoginItem: (on) => calls.push(['login', on]),
  openExternal: async (u) => calls.push(['open', u]),
  automationMessages: () => fx.automation || null,
  resetTcc: fx.noReset ? undefined : async (svc) => {
    calls.push(['reset', svc]);
    if (fx.resetFails) throw new Error('tccutil: not permitted');
    return true;
  },
};
sc.requestGrant(fx.key, env).then((r) => console.log(JSON.stringify({ r, calls })));
"""


def _grant(**fx) -> dict:
    p = subprocess.run(["node", "-e", GRANT, json.dumps(fx)], cwd=str(DESKTOP),
                       capture_output=True, text=True, timeout=60)
    assert p.returncode == 0, p.stderr
    return json.loads(p.stdout.strip().splitlines()[-1])


def test_accessibility_click_raises_the_macos_prompt_then_opens_the_pane():
    out = _grant(key="accessibility")
    assert ["ax", True] in out["calls"], "the click must ASK (prompt=true) so Neo is listed"
    assert ["open", "x-apple.systempreferences:com.apple.preference.security?Privacy_Accessibility"] in out["calls"]


def test_screen_click_requests_capture_before_opening_the_pane():
    out = _grant(key="screen")
    names = [c[0] for c in out["calls"]]
    assert names.index("screen") < names.index("open")


def test_full_disk_has_no_prompt_so_neo_is_shown_in_finder():
    out = _grant(key="full_disk")
    assert ["reveal"] in out["calls"] and out["r"]["revealed"] is True
    assert any(c[0] == "open" for c in out["calls"])


def test_an_already_granted_item_opens_nothing():
    out = _grant(key="full_disk", fda=True)
    assert out["r"]["granted"] is True
    assert not any(c[0] in ("open", "reveal") for c in out["calls"])


def test_automation_pokes_messages_and_login_item_just_turns_on():
    assert ["poke"] in _grant(key="automation_messages")["calls"]
    out = _grant(key="login_item")
    assert ["login", True] in out["calls"] and not any(c[0] == "open" for c in out["calls"])


def test_unknown_item_touches_nothing():
    out = _grant(key="camera")
    assert out["calls"] == [] and out["r"]["error"]


def test_bundle_path_from_the_executable():
    p = subprocess.run(["node", "-e",
        "const sc=require('./setup_check');console.log(JSON.stringify([sc.bundlePath('/Applications/Neo.app/Contents/MacOS/Neo'),sc.bundlePath('/usr/bin/x')]))"],
        cwd=str(DESKTOP), capture_output=True, text=True, timeout=60)
    assert json.loads(p.stdout) == ["/Applications/Neo.app", None]


def test_neo_links_open_and_setup_parse_and_reject_strangers():
    p = subprocess.run(["node", "-e", """
const d=require('./deeplink');
console.log(JSON.stringify(['neo://open','neo://setup?item=screen','neo://setup?item=camera','neo://wipe','https://x/setup?item=screen'].map(d.parseAction)));
"""], cwd=str(DESKTOP), capture_output=True, text=True, timeout=60)
    r = json.loads(p.stdout)
    assert r[0] == {"ok": True, "action": "open"}
    assert r[1] == {"ok": True, "action": "setup", "item": "screen"}
    assert [x["ok"] for x in r[2:]] == [False, False, False]


# --- a granted permission is never asked for again --------------------------
#
# Two halves: the signature (an ad-hoc build
# voided grants on every update; neo/release/desktop_sign.py, bundle.js) and
# the click: 0.8.4 fired the PROMPTING calls on every Grant click, granted or
# not, and a stale row left by an older build made macOS show no prompt at all.

def _plan(key, granted):
    p = subprocess.run(["node", "-e",
        "const sc=require('./setup_check');"
        "console.log(JSON.stringify(sc.grantPlan(process.argv[1], JSON.parse(process.argv[2]))))",
        key, json.dumps(granted)], cwd=str(DESKTOP), capture_output=True, text=True, timeout=60)
    assert p.returncode == 0, p.stderr
    return json.loads(p.stdout)


def test_grant_plan_table():
    for key in ("accessibility", "screen", "full_disk", "automation_messages"):
        assert _plan(key, True) == {"request": False, "reset": None, "pane": False}, key
        assert _plan(key, None) == {"request": True, "reset": None, "pane": True}, key
        assert _plan(key, False)["request"] is True and _plan(key, False)["reset"], key
    assert _plan("accessibility", False)["reset"] == "Accessibility"
    assert _plan("screen", False)["reset"] == "ScreenCapture"
    assert _plan("full_disk", False)["reset"] == "SystemPolicyAllFiles"
    assert _plan("automation_messages", False)["reset"] == "AppleEvents"
    assert _plan("login_item", True) == {"request": True, "reset": None, "pane": False}
    assert _plan("camera", False) == {"request": False, "reset": None, "pane": False}


def test_granted_accessibility_is_never_requested_again():
    out = _grant(key="accessibility", ax=True)
    assert out["r"]["granted"] is True
    assert ["ax", True] not in out["calls"], "a granted item must not hit the prompting API"
    assert not any(c[0] in ("open", "reset") for c in out["calls"])


def test_granted_screen_is_never_requested_again():
    out = _grant(key="screen", screen="granted")
    assert out["calls"] == [], out["calls"]


def test_granted_automation_is_never_poked_again():
    out = _grant(key="automation_messages", automation="granted")
    assert out["calls"] == [], out["calls"]


def test_a_stale_grant_is_cleared_before_asking():
    """The switch looks ON but macOS says no: clear Neo's row, THEN ask, so
    macOS shows its real prompt instead of nothing."""
    out = _grant(key="accessibility", ax=False)
    names = [c[0] for c in out["calls"]]
    assert ["reset", "Accessibility"] in out["calls"]
    assert names.index("reset") < out["calls"].index(["ax", True]) < names.index("open")
    assert out["r"]["reset"] == "Accessibility"


def test_cant_tell_never_resets():
    out = _grant(key="automation_messages")          # no evidence either way
    assert not any(c[0] == "reset" for c in out["calls"])
    assert ["poke"] in out["calls"]


def test_a_failed_reset_still_asks_and_opens_the_pane():
    out = _grant(key="screen", screen="denied", resetFails=True)
    names = [c[0] for c in out["calls"]]
    assert "screen" in names and "open" in names
    assert "not permitted" in out["r"]["resetError"] and out["r"]["reset"] is None


def test_the_beat_never_resets_anything():
    out = run(ax=False, screen="denied", fdaErr="EPERM", login=False, advanceMs=10**7)
    assert not any(c[0] == "reset" for c in out["calls"])
    assert ["ax", True] not in out["calls"]
