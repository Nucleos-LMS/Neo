"""Neo finds older Neo / Echo apps on a Mac and offers to remove them.

The installer should check for other installed copies and ask before replacing
them. desktop/old_copies.js does the finding and the removing; it
is pure, so these drive the REAL module under node with a fake Mac (folders,
Info.plist ids, processes, login items) and fake trash/kill. Nothing here
touches a real filesystem outside the fixture.
"""
from __future__ import annotations

import json
import shutil
import subprocess
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[3]
DESKTOP = REPO / "desktop"
MOD = DESKTOP / "old_copies.js"

pytestmark = pytest.mark.skipif(
    shutil.which("node") is None or not MOD.exists(),
    reason="node (or desktop/old_copies.js) not available",
)

HOME = "/Users/pat"
RUNNING = "/Applications/Neo.app"

# The fake Mac. `links` maps a path to what it resolves to (symlinks).
HARNESS = r"""
const oc = require('./old_copies');
const path = require('path');
const fx = JSON.parse(process.argv[1]);
function real(p) {
  // resolve the longest linked prefix
  let best = '';
  for (const k of Object.keys(fx.links || {})) {
    if ((p === k || p.startsWith(k + '/')) && k.length > best.length) best = k;
  }
  return best ? fx.links[best] + p.slice(best.length) : p;
}
const exists = (p) => {
  const r = real(p);
  if ((fx.files || []).includes(r)) return true;
  for (const [d, names] of Object.entries(fx.dirs || {})) {
    if (d === r) return true;
    if (names.some((n) => path.join(d, n) === r)) return true;
  }
  return false;
};
const view = {
  platform: fx.platform || 'darwin', home: fx.home, execPath: fx.execPath,
  appVersion: fx.appVersion || '0.7.0',
  listDir: async (d) => { const r = real(d); if (!(r in (fx.dirs || {}))) throw new Error('ENOENT'); return fx.dirs[r]; },
  realpath: async (p) => { if (!exists(p) && !(real(p) in (fx.dirs||{}))) throw new Error('ENOENT'); return real(p); },
  readBundleInfo: async (p) => (fx.bundles || {})[real(p)] || null,
  readLaunchAgentLabel: async (p) => (fx.labels || {})[p] || '',
  processes: async () => fx.procs || [],
  loginItemPaths: fx.loginItems === undefined ? undefined : async () => {
    if (fx.loginItems === 'denied') throw new Error('-1743 not authorized');
    return fx.loginItems;
  },
};
const log = [];
const alive = new Set((fx.procs || []).map((p) => p.pid));
const ops = Object.assign({}, view, {
  selfPid: fx.selfPid || 999,
  graceMs: fx.graceMs == null ? 0 : fx.graceMs,
  kill: (pid, sig) => { log.push(['kill', pid, sig]); if (sig === 'SIGKILL' || !fx.ignoreTerm) alive.delete(pid); },
  isAlive: (pid) => alive.has(pid),
  sleep: async () => {},
  trash: async (p) => { if ((fx.trashFails || []).includes(p)) throw new Error('EPERM: operation not permitted'); log.push(['trash', p]); },
  unloadLaunchAgent: async (p) => { log.push(['unload', p]); },
  removeLoginItem: async (p) => { log.push(['loginitem', p]); },
});
(async () => {
  const items = fx.items || await oc.detect(view);
  let results = null;
  if (fx.select) {
    const ids = fx.select === 'all' ? items.map((i) => i.id) : fx.select;
    results = await oc.removeSelected(items, ids, ops);
  }
  console.log(JSON.stringify({ items, results, log }));
})().catch((e) => { console.error(e && e.stack || e); process.exit(1); });
"""


def run(fx: dict) -> dict:
    p = subprocess.run(["node", "-e", HARNESS, json.dumps(fx)], cwd=str(DESKTOP),
                       capture_output=True, text=True, timeout=60)
    assert p.returncode == 0, p.stderr
    return json.loads(p.stdout.strip().splitlines()[-1])


def mac(**over) -> dict:
    """A Mac where Neo 0.7.0 runs from /Applications/Neo.app and the old Echo
    0.6.6 sits in /Applications, running, with its downloads around."""
    fx = {
        "home": HOME,
        "execPath": RUNNING + "/Contents/MacOS/Neo",
        "appVersion": "0.7.0",
        "dirs": {
            "/Applications": ["Neo.app", "Echo.app", "Safari.app"],
            f"{HOME}/Applications": [],
            f"{HOME}/Downloads": ["Neo-mac-arm64-1117.tgz", "Neo2-mac-x.tgz", "Echo-0.6.6.dmg",
                                   "Neo-mac-AppleSilicon.zip", "taxes.pdf", "Neon-notes.zip"],
            f"{HOME}/Library/LaunchAgents": ["com.nucleos.echo.desktop.plist", "com.google.keystone.plist"],
            f"{HOME}/.echo-desktop": ["config.json"],
        },
        "bundles": {
            "/Applications/Neo.app": {"id": "com.neo.desktop", "version": "0.7.0"},
            "/Applications/Echo.app": {"id": "com.nucleos.echo.desktop", "version": "0.6.6"},
            "/Applications/Safari.app": {"id": "com.apple.Safari", "version": "18"},
        },
        "labels": {
            f"{HOME}/Library/LaunchAgents/com.nucleos.echo.desktop.plist": "com.nucleos.echo.desktop",
            f"{HOME}/Library/LaunchAgents/com.google.keystone.plist": "com.google.keystone.agent",
        },
        "procs": [
            {"pid": 1, "ppid": 0, "command": "/sbin/launchd"},
            {"pid": 999, "ppid": 1, "command": RUNNING + "/Contents/MacOS/Neo"},
            {"pid": 500, "ppid": 1, "command": "/Applications/Echo.app/Contents/MacOS/Echo"},
            {"pid": 501, "ppid": 500, "command": "/Applications/Echo.app/Contents/Frameworks/Echo Helper.app/Contents/MacOS/Echo Helper"},
            {"pid": 502, "ppid": 500, "command": "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome"},
            {"pid": 700, "ppid": 1, "command": "/Applications/Safari.app/Contents/MacOS/Safari"},
        ],
        "loginItems": ["/Applications/Echo.app"],
    }
    fx.update(over)
    return fx


def paths(items):
    return sorted(i["path"] for i in items)


# ------------------------------------------------------------- detection

def test_old_echo_is_found_with_version_and_running():
    items = run(mac())["items"]
    echo = [i for i in items if i["path"] == "/Applications/Echo.app"]
    assert len(echo) == 1
    e = echo[0]
    assert e["kind"] == "app" and e["version"] == "0.6.6" and e["running"] is True
    assert e["pids"] == [500] and e["checked"] is True and e.get("loginItem") is True


def test_running_bundle_is_never_listed():
    items = run(mac())["items"]
    assert RUNNING not in paths(items)
    # ...even when it runs through a symlinked path
    fx = mac(execPath="/Users/pat/link-to-apps/Neo.app/Contents/MacOS/Neo",
             links={"/Users/pat/link-to-apps": "/Applications"})
    assert RUNNING not in paths(run(fx)["items"])


def test_unrelated_app_with_the_same_name_is_ignored():
    fx = mac()
    fx["bundles"]["/Applications/Echo.app"] = {"id": "com.someone.echo", "version": "3.1"}
    items = run(fx)["items"]
    assert "/Applications/Echo.app" not in paths(items)
    assert "/Applications/Safari.app" not in paths(items)


def test_interim_neo_builds_in_user_applications_and_downloads():
    fx = mac()
    fx["dirs"][f"{HOME}/Applications"] = ["Neo.app"]
    fx["dirs"][f"{HOME}/Downloads"].append("Neo.app")
    fx["bundles"][f"{HOME}/Applications/Neo.app"] = {"id": "com.neo.desktop", "version": "0.6.9"}
    fx["bundles"][f"{HOME}/Downloads/Neo.app"] = {"id": "com.neo.desktop", "version": "0.6.8"}
    items = {i["path"]: i for i in run(fx)["items"]}
    assert items[f"{HOME}/Applications/Neo.app"]["checked"] is True
    assert items[f"{HOME}/Downloads/Neo.app"]["kind"] == "app"


def test_a_newer_neo_is_listed_but_not_preticked():
    fx = mac()
    fx["dirs"][f"{HOME}/Applications"] = ["Neo.app"]
    fx["bundles"][f"{HOME}/Applications/Neo.app"] = {"id": "com.neo.desktop", "version": "0.8.0"}
    it = [i for i in run(fx)["items"] if i["path"] == f"{HOME}/Applications/Neo.app"][0]
    assert it["checked"] is False and "newer" in it["note"]


def test_translocated_run_never_offers_its_own_original():
    fx = mac(execPath="/private/var/folders/x/T/AppTranslocation/ABC/d/Neo.app/Contents/MacOS/Neo")
    fx["dirs"][f"{HOME}/Downloads"].append("Neo.app")
    fx["bundles"][f"{HOME}/Downloads/Neo.app"] = {"id": "com.neo.desktop", "version": "0.7.0"}
    got = paths(run(fx)["items"])
    assert f"{HOME}/Downloads/Neo.app" not in got
    assert RUNNING not in got  # same version, could be the one in use


def test_download_globs():
    items = run(mac())["items"]
    dl = sorted(i["name"] for i in items if i["kind"] == "download")
    assert dl == ["Echo-0.6.6.dmg", "Neo-mac-AppleSilicon.zip", "Neo-mac-arm64-1117.tgz", "Neo2-mac-x.tgz"]


def test_a_name_only_match_is_never_preticked_and_says_so():
    fx = mac()
    # Someone else's files that happen to fit the patterns.
    fx["dirs"][f"{HOME}/Downloads"] += ["Echo-song-stems.zip", "Neo-holiday-photos.zip"]
    dl = {i["name"]: i for i in run(fx)["items"] if i["kind"] == "download"}
    assert {"Echo-song-stems.zip", "Neo-holiday-photos.zip", "Echo-0.6.6.dmg"} <= set(dl)
    for name, it in dl.items():
        assert it["checked"] is False, name
        assert "file name only" in it["note"], name


def test_a_login_helper_known_only_by_file_name_is_not_preticked():
    plist = f"{HOME}/Library/LaunchAgents/com.nucleos.echo.desktop.plist"
    fx = mac(labels={plist: "com.nucleos.echo.desktop"})
    it = [i for i in run(fx)["items"] if i["path"] == plist][0]
    assert it["checked"] is True and it["note"] == ""
    fx = mac(labels={plist: "org.example.other"})
    it = [i for i in run(fx)["items"] if i["path"] == plist][0]
    assert it["checked"] is False and "file name only" in it["note"]


def test_launch_agent_match():
    items = run(mac())["items"]
    la = [i for i in items if i["kind"] == "launchagent"]
    assert [i["path"] for i in la] == [f"{HOME}/Library/LaunchAgents/com.nucleos.echo.desktop.plist"]


def test_login_item_permission_denied_is_tolerated():
    items = run(mac(loginItems="denied"))["items"]
    echo = [i for i in items if i["path"] == "/Applications/Echo.app"][0]
    assert not echo.get("loginItem")


def test_login_items_not_asked_when_no_app_found():
    fx = mac(loginItems="denied")
    fx["dirs"]["/Applications"] = ["Neo.app"]
    # would throw inside the fake if asked; detection still succeeds
    assert all(i["kind"] != "app" for i in run(fx)["items"])


def test_non_mac_returns_nothing():
    for plat in ("win32", "linux"):
        r = run(mac(platform=plat, select="all"))
        assert r["items"] == [] and r["log"] == []


def test_nothing_found_on_a_clean_mac():
    fx = mac(loginItems=[])
    fx["dirs"]["/Applications"] = ["Neo.app", "Safari.app"]
    fx["dirs"][f"{HOME}/Downloads"] = ["taxes.pdf"]
    fx["dirs"][f"{HOME}/Library/LaunchAgents"] = []
    assert run(fx)["items"] == []


# --------------------------------------------------------------- removal

def test_only_selected_items_are_touched():
    r = run(mac(select=["download:/Users/pat/Downloads/Echo-0.6.6.dmg"]))
    assert r["log"] == [["trash", f"{HOME}/Downloads/Echo-0.6.6.dmg"]]
    assert [x["ok"] for x in r["results"]] == [True]
    assert r["results"][0]["message"] == "Removed (in Trash)"


def test_running_old_app_is_quit_then_trashed_and_its_login_item_removed():
    r = run(mac(select=["app:/Applications/Echo.app"]))
    assert r["log"] == [
        ["kill", 500, "SIGTERM"],
        ["trash", "/Applications/Echo.app"],
        ["loginitem", "/Applications/Echo.app"],
    ]


def test_sigkill_only_that_pid_tree_when_term_is_ignored():
    r = run(mac(select=["app:/Applications/Echo.app"], ignoreTerm=True))
    kills = [x for x in r["log"] if x[0] == "kill"]
    assert kills[0] == ["kill", 500, "SIGTERM"]
    killed = sorted(x[1] for x in kills if x[2] == "SIGKILL")
    assert killed == [500, 501, 502]  # the old app and its children only
    assert all(x[1] not in (1, 700, 999) for x in kills)


def test_launch_agent_is_unloaded_then_trashed():
    p = f"{HOME}/Library/LaunchAgents/com.nucleos.echo.desktop.plist"
    r = run(mac(select=["launchagent:" + p]))
    assert r["log"] == [["unload", p], ["trash", p]]


def test_trash_failure_is_reported_plainly_with_show_in_finder():
    r = run(mac(select=["app:/Applications/Echo.app"], trashFails=["/Applications/Echo.app"]))
    res = r["results"][0]
    assert res["ok"] is False and res["canReveal"] is True
    assert res["message"].startswith("Couldn't remove:") and "Show in Finder" in res["message"]
    assert not any(x[0] == "loginitem" for x in r["log"])


def _crafted(path: str, kind: str = "download") -> dict:
    return {"id": "x:" + path, "kind": kind, "name": "x", "path": path, "location": "", "running": False,
            "pids": [], "checked": True}


@pytest.mark.parametrize("bad", [
    f"{HOME}/Downloads/../.echo-desktop",
    f"{HOME}/Downloads/../Documents/thesis.docx",
    f"{HOME}/.echo-desktop",
    f"{HOME}/.echo-desktop/config.json",
    f"{HOME}/.neo-desktop",                   # the config dir after the rename
    f"{HOME}/.neo-desktop/chrome-profile",
    f"{HOME}/Downloads/../.neo-desktop",
    f"{HOME}/Documents/Neo-old.zip",
    "/Applications/Utilities/Echo.app",       # not top level
    "/System/Applications/Mail.app",
    "Downloads/Neo-x.zip",                     # relative
    "/Applications",
])
def test_paths_outside_the_allowlist_are_refused(bad):
    fx = mac(items=[_crafted(bad)], select=["x:" + bad])
    fx["files"] = [bad]
    r = run(fx)
    assert r["log"] == []
    assert r["results"][0]["ok"] is False and r["results"][0]["message"].startswith("Couldn't remove:")


def test_symlink_out_of_the_allowed_folders_is_refused():
    link = f"{HOME}/Downloads/Neo-mac-trap.zip"
    fx = mac(items=[_crafted(link)], select=["x:" + link],
             links={link: f"{HOME}/.echo-desktop"})
    r = run(fx)
    assert r["log"] == [] and r["results"][0]["ok"] is False
    link3 = f"{HOME}/Downloads/Neo-mac-trap3.zip"
    fx = mac(items=[_crafted(link3)], select=["x:" + link3],
             links={link3: f"{HOME}/.neo-desktop"})
    r = run(fx)
    assert r["log"] == [] and r["results"][0]["ok"] is False
    link2 = f"{HOME}/Downloads/Neo-mac-trap2.zip"
    fx = mac(items=[_crafted(link2)], select=["x:" + link2],
             links={link2: f"{HOME}/Documents/important"})
    fx["files"] = [f"{HOME}/Documents/important"]
    r = run(fx)
    assert r["log"] == [] and r["results"][0]["ok"] is False


def test_path_written_outside_the_allowlist_is_refused_even_if_it_resolves_inside():
    # ~/Desktop is a link into ~/Downloads: the realpath is "allowed", the
    # path as written is not. Only the folders themselves count.
    bad = f"{HOME}/Desktop/Neo-mac-x.zip"
    fx = mac(items=[_crafted(bad)], select=["x:" + bad],
             links={f"{HOME}/Desktop": f"{HOME}/Downloads"})
    fx["dirs"][f"{HOME}/Downloads"].append("Neo-mac-x.zip")
    r = run(fx)
    assert r["log"] == [] and r["results"][0]["ok"] is False


def test_running_bundle_is_refused_even_if_handed_in():
    fx = mac(items=[_crafted(RUNNING, "app")], select=["x:" + RUNNING])
    r = run(fx)
    assert r["log"] == [] and r["results"][0]["ok"] is False


def test_select_all_never_touches_the_config_dir_or_unlisted_things():
    r = run(mac(select="all"))
    touched = [x[1] for x in r["log"] if x[0] in ("trash", "unload")]
    assert touched and all(".echo-desktop" not in t for t in touched)
    assert "/Applications/Safari.app" not in touched and RUNNING not in touched
    assert f"{HOME}/Downloads/taxes.pdf" not in touched
    assert f"{HOME}/Library/LaunchAgents/com.google.keystone.plist" not in touched


def test_module_has_no_delete_path():
    src = MOD.read_text()
    for bad in ("rmSync", "unlink", "rmdir", "fs.rm(", "promises.rm", "'rm'", '"rm"', "/bin/rm"):
        assert bad not in src, bad
    assert "trashItem" in src


# ---------------------------------------------------------------- wiring

def test_main_wires_the_window_menu_and_launch_check():
    src = (DESKTOP / "main.js").read_text()
    assert "require('./old_copies')" in src
    assert "old_copies.html" in src and "old_copies_preload.js" in src
    assert "Find old versions…" in src
    assert "maybeCheckOldCopies()" in src
    assert "oldCopiesDontAsk" in src and "oldCopiesCheckedVersion" in src
    for ch in ("oldcopies:list", "oldcopies:remove", "oldcopies:notnow", "oldcopies:reveal"):
        assert f"ipcMain.handle('{ch}'" in src
    # the renderer only ever hands back ids; main maps them to its own items
    remove = src.split("ipcMain.handle('oldcopies:remove'", 1)[1][:500]
    assert "removeSelected(oldCopiesItems, ids" in remove and "shell.trashItem" in remove


def test_config_persists_the_new_settings(tmp_path):
    import os
    env = dict(os.environ, HOME=str(tmp_path), USERPROFILE=str(tmp_path))
    p = subprocess.run(["node", "-e", "const c=require('./config');c.save({oldCopiesDontAsk:true,"
                        "oldCopiesCheckedVersion:'0.7.1'});console.log(JSON.stringify(c.load()))"],
                       cwd=str(DESKTOP), env=env, capture_output=True, text=True, timeout=60)
    assert p.returncode == 0, p.stderr
    cfg = json.loads(p.stdout.strip())
    assert cfg["oldCopiesDontAsk"] is True and cfg["oldCopiesCheckedVersion"] == "0.7.1"


def test_window_is_sandboxed_plain_and_ships():
    html = (DESKTOP / "old_copies.html").read_text()
    assert "Content-Security-Policy" in html
    assert "Other copies of Neo found" in html
    assert "We found one or more older Neo or Echo apps on this Mac." in html
    for s in ("Remove selected", "Not now", "Don't ask again", "(running)", "Show in Finder"):
        assert s in html
    assert "innerHTML" not in html  # item names are text, never markup
    assert "nucleos" not in html.lower()
    pre = (DESKTOP / "old_copies_preload.js").read_text()
    assert "contextBridge" in pre
    pkg = json.loads((DESKTOP / "package.json").read_text())
    for f in ("old_copies.js", "old_copies.html", "old_copies_preload.js"):
        assert f in pkg["build"]["files"]
    src = (DESKTOP / "main.js").read_text()
    win = src.split("function createOldCopiesWindow()", 1)[1][:900]
    assert "sandbox: true" in win and "contextIsolation: true" in win and "nodeIntegration: false" in win
