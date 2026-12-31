"""The Mac app installs its own updates.

Before auto-update, desktop/updater.js checked every SIX HOURS and then waited for a tap
on a dialog, on a laptop whose owner is usually not sitting at it. The cost
was not the tap: it was that a shipped fix could sit uninstalled for days
and look exactly like a fix that did not work.

These drive the REAL updater.js under node. The swap itself (tar, codesign,
mv) cannot run on this Linux box, so makeTick() takes its three
collaborators injected — the decision tree under test is the shipped one.
"""
from __future__ import annotations

import json
import shutil
import subprocess
import textwrap
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[3]
UPDATER_JS = REPO / "desktop" / "updater.js"
CONFIG_JS = REPO / "desktop" / "config.js"

pytestmark = pytest.mark.skipif(
    shutil.which("node") is None or not UPDATER_JS.exists(),
    reason="node (or desktop/updater.js) not available",
)

# A stand-in for electron's app + BrowserWindow, injected before updater.js
# is required so the module under test is the real one.
HARNESS = """
const Module = require('module');
const origLoad = Module._load;
const electronStub = {
  app: { getVersion: () => '0.5.0', relaunch: () => {}, exit: () => {} },
  BrowserWindow: { getAllWindows: () => (global.__windows || []) }
};
Module._load = function (request, parent, isMain) {
  if (request === 'electron') return electronStub;
  return origLoad.apply(this, arguments);
};
const updater = require(process.env.UPDATER_JS);
const out = { log: [], prompted: [], installed: 0 };
const log = (l) => out.log.push(l);
"""


def _run(body: str, tmp_path: Path) -> dict:
    # node -e is CommonJS: no top-level await, so the body runs in an IIFE.
    script = (
        HARNESS
        + "(async () => {\n"
        + textwrap.indent(textwrap.dedent(body), "  ")
        + "\n  console.log(JSON.stringify(out));\n"
        + "})().catch((e) => { console.error(e); process.exit(1); });\n"
    )
    res = subprocess.run(
        ["node", "-e", script],
        capture_output=True,
        text=True,
        timeout=60,
        env={
            "UPDATER_JS": str(UPDATER_JS),
            "HOME": str(tmp_path),
            "PATH": f"{Path(shutil.which('node')).parent}:/usr/bin:/bin",
        },
    )
    assert res.returncode == 0, res.stderr
    return json.loads(res.stdout.strip().splitlines()[-1])


def test_a_new_version_installs_itself_with_no_prompt(tmp_path: Path) -> None:
    out = _run(
        """
        const tick = updater.makeTick(log, (v) => out.prompted.push(v), {
          check: async () => '0.6.0',
          hold: async () => null,
          install: async () => { out.installed += 1; },
          loadConfig: () => ({})
        });
        await tick();
        """,
        tmp_path,
    )
    assert out["installed"] == 1
    assert out["prompted"] == [], "auto-update must not also nag"


def test_it_waits_rather_than_yanking_the_app_out_from_under_a_run(
    tmp_path: Path,
) -> None:
    """A relaunch mid-run kills the run. Hold, then take the next window."""
    out = _run(
        """
        let busy = 'a browser run is using the bridge (2 tabs open)';
        const tick = updater.makeTick(log, (v) => out.prompted.push(v), {
          check: async () => '0.6.0',
          hold: async () => busy,
          install: async () => { out.installed += 1; },
          loadConfig: () => ({})
        });
        await tick();
        out.heldInstalls = out.installed;
        busy = null;           // the run finishes
        await tick();
        """,
        tmp_path,
    )
    assert out["heldInstalls"] == 0
    assert out["installed"] == 1, "the next tick must install, not give up"
    assert any("holding" in line for line in out["log"])
    assert out["prompted"] == []


def test_turning_the_setting_off_restores_the_prompt(tmp_path: Path) -> None:
    out = _run(
        """
        const tick = updater.makeTick(log, (v) => out.prompted.push(v), {
          check: async () => '0.6.0',
          hold: async () => null,
          install: async () => { out.installed += 1; },
          loadConfig: () => ({ autoUpdate: false })
        });
        await tick();
        await tick();
        """,
        tmp_path,
    )
    assert out["installed"] == 0
    assert out["prompted"] == ["0.6.0"], "one dialog per version, not one per tick"


def test_a_failed_install_prompts_once_and_stops_retrying(tmp_path: Path) -> None:
    """Otherwise a build that cannot install retries every half hour, forever."""
    out = _run(
        """
        const tick = updater.makeTick(log, (v) => out.prompted.push(v), {
          check: async () => '0.6.0',
          hold: async () => null,
          install: async () => { out.installed += 1; throw new Error('codesign failed'); },
          loadConfig: () => ({})
        });
        await tick();
        await tick();
        await tick();
        """,
        tmp_path,
    )
    assert out["installed"] == 1, "one attempt, not one per tick"
    assert out["prompted"] == ["0.6.0"]


def test_an_open_window_holds_the_swap(tmp_path: Path) -> None:
    out = _run(
        """
        global.__windows = [{ isDestroyed: () => false, isVisible: () => true }];
        out.reason = await updater.holdReason({});
        global.__windows = [{ isDestroyed: () => false, isVisible: () => false }];
        out.hidden = await updater.holdReason({});
        """,
        tmp_path,
    )
    assert out["reason"] == "a Neo window is open"
    assert out["hidden"] is None, "a window nobody can see is not a reason to wait"


def test_open_tabs_on_the_bridge_chrome_hold_the_swap(tmp_path: Path) -> None:
    """The busy signal is Chrome's own target list. Since 0.8.0 Chrome speaks
    only on the bridge's private pipe (no port to poll), so the bridge answers
    for it through setBridgeProbe (main.js wires bridge.pageTargets())."""
    out = _run(
        """
        out.unwired = await updater.holdReason({});
        let pages = [{ type: 'page', url: 'https://example.test/' }];
        updater.setBridgeProbe(async () => pages);
        out.busy = await updater.holdReason({});
        pages = [];                                  // windowless, idle
        out.idle = await updater.holdReason({});
        updater.setBridgeProbe(async () => { throw new Error('no chrome'); });
        out.noChrome = await updater.holdReason({});
        updater.setBridgeProbe(() => new Promise(() => {}));   // wedged
        const t0 = Date.now();
        out.wedged = await updater.holdReason({});
        out.wedgedMs = Date.now() - t0;
        updater.setBridgeProbe(null);
        """,
        tmp_path,
    )
    assert out["unwired"] is None, "no bridge wired: nothing to interrupt"
    assert out["busy"] == "a browser run is using the bridge (1 tab open)"
    assert out["idle"] is None, "a windowless idle Chrome is not busy"
    assert out["noChrome"] is None, "no Chrome at all is not a reason to wait"
    assert out["wedged"] is None and out["wedgedMs"] < 5000, "a stuck probe must not stall the check"


def test_main_wires_the_bridge_probe() -> None:
    src = (REPO / "desktop" / "main.js").read_text()
    assert "updater.setBridgeProbe(() => bridge.pageTargets())" in src


def test_the_check_is_frequent_enough_to_matter(tmp_path: Path) -> None:
    out = _run("out.interval = updater.CHECK_INTERVAL_MS;", tmp_path)
    assert out["interval"] <= 60 * 60 * 1000, "a six-hour poll is not 'auto refresh'"


def test_auto_update_is_the_default_and_is_persisted() -> None:
    src = CONFIG_JS.read_text()
    assert "autoUpdate: true" in src
    assert "autoUpdate" in (REPO / "desktop" / "settings.html").read_text(), (
        "a default this strong needs a visible off switch"
    )


def test_a_swap_that_changed_nothing_does_not_loop(tmp_path: Path) -> None:
    """An install that "succeeds" without changing the running version would
    otherwise download, swap and relaunch every half hour, taking the bridge
    down each time."""
    out = _run(
        """
        const tick = updater.makeTick(log, (v) => out.prompted.push(v), {
          check: async () => '0.6.0',
          hold: async () => null,
          install: async () => { out.installed += 1; },
          loadConfig: () => ({}),
          swapDidNotTake: () => true
        });
        await tick();
        await tick();
        """,
        tmp_path,
    )
    assert out["installed"] == 0
    assert out["prompted"] == ["0.6.0"]


def test_a_hold_that_never_lifts_stops_being_a_hold(tmp_path: Path) -> None:
    """A leaked tab must not defer an update forever.

    An Air held every tick for a day — 30 abandoned pages from
    earlier automation runs sat on its bridge Chrome, so `holdReason` said "a
    browser run is using the bridge" on every check. The build it kept
    refusing was 0.5.1, which fixes that Air's own bridge bug. The hold is
    for a run in flight and a window in use; neither lasts four hours.
    """
    out = _run(
        """
        const tick = updater.makeTick(log, (v) => out.prompted.push(v), {
          check: async () => '0.6.0',
          hold: async () => 'a browser run is using the bridge (30 tabs open)',
          install: async () => { out.installed += 1; },
          loadConfig: () => ({})
        });
        out.ticksBeforeInstall = 0;
        for (let i = 0; i < 20 && out.installed === 0; i += 1) {
          await tick();
          out.ticksBeforeInstall += 1;
        }
        out.state = updater.getState();
        """,
        tmp_path,
    )
    assert out["installed"] == 1, "a permanent hold must eventually install"
    assert out["ticksBeforeInstall"] == updater_max_holds() + 1
    assert any("installing anyway" in line for line in out["log"])
    # And the counter resets, so the next version gets its own full grace.
    assert out["state"]["heldTicks"] == 0


def updater_max_holds() -> int:
    """MAX_CONSECUTIVE_HOLDS, read from the shipped module (not duplicated)."""
    res = subprocess.run(
        ["node", "-e",
         "const M=require('module');const o=M._load;M._load=function(r){"
         "if(r==='electron')return {app:{getVersion:()=>'0.5.0'}};"
         "return o.apply(this,arguments)};"
         "console.log(require(process.env.UPDATER_JS).MAX_CONSECUTIVE_HOLDS)"],
        capture_output=True, text=True, timeout=60,
        env={"UPDATER_JS": str(UPDATER_JS), "PATH": f"{Path(shutil.which('node')).parent}:/usr/bin:/bin"},
    )
    assert res.returncode == 0, res.stderr
    return int(res.stdout.strip())


def test_the_hold_reason_is_reported_not_just_logged(tmp_path: Path) -> None:
    """The web app can only offer an update if it knows one is being held.
    'Holding for 30 tabs' and 'up to date' looked identical from Neo."""
    out = _run(
        """
        const tick = updater.makeTick(log, (v) => out.prompted.push(v), {
          check: async () => '0.6.0',
          hold: async () => 'a Neo window is open',
          install: async () => { out.installed += 1; },
          loadConfig: () => ({})
        });
        await tick();
        out.held = updater.getState();
        """,
        tmp_path,
    )
    assert out["held"]["hold"] == "a Neo window is open"
    assert out["held"]["heldTicks"] == 1


def test_a_tap_in_echo_installs_through_the_hold(tmp_path: Path) -> None:
    """updateNow is the web app's button. The person tapping it IS the
    decision the hold exists to protect, so it does not wait for one."""
    out = _run(
        """
        global.__windows = [{ isDestroyed: () => false, isVisible: () => true }];
        const why = await updater.holdReason({});
        out.wouldHold = why;
        try { await updater.updateNow(log); } catch (e) { out.err = String(e.message); }
        """,
        tmp_path,
    )
    assert out["wouldHold"], "a visible window must hold a BACKGROUND update"
    # No installed build on this box, so the install refuses there — which
    # proves updateNow went STRAIGHT to installUpdate instead of returning on
    # a hold.
    assert "not running from an installed build" in out.get("err", "")


# The app offers auto-update when it is off, and the person can choose not to
# see that message again.
def test_auto_update_off_is_offered_until_dismissed(tmp_path: Path) -> None:
    out = _run(
        """
        out.r = [
          updater.autoUpdateAsk({ autoUpdate: true }),
          updater.autoUpdateAsk({}),
          updater.autoUpdateAsk({ autoUpdate: false }),
          updater.autoUpdateAsk({ autoUpdate: false, autoUpdateAskDismissed: true }),
          updater.autoUpdateAsk(null),
        ];
        """,
        tmp_path,
    )
    assert out["r"] == [None, None, "offer", None, None]


def test_main_offers_auto_update_with_dont_show_again() -> None:
    main = (REPO / "desktop" / "main.js").read_text()
    cfg = CONFIG_JS.read_text()
    assert "autoUpdateAskDismissed: false" in cfg
    assert "maybeOfferAutoUpdate()" in main, "asked at launch"
    assert "Don't show this again" in main
    assert "config.save({ autoUpdateAskDismissed: true })" in main
    assert "Always install updates automatically" in main, "and on the update prompt"
