"""An update the server cannot deliver for your platform is not an update.

the super admin: "I press this and it doesn't restart or update, pls help" —
a screenshot of his Mac mini offering Neo 0.6.3 over 0.4.0, whose "Install &
Relaunch" button did nothing at all, twice, on two different Macs.

What had happened: 0.6.3 was published for WINDOWS only, and the publish
hand-wrote a manifest of {"version": "0.6.3", "win": {...}} — the mac section
was simply gone. One top-level version describes whichever platform shipped
last, so from then on:

  * every Mac compared 0.6.3 to its own build and said "behind";
  * the server offered an Update button and queued the command;
  * the app's installer looked up manifest.mac[arch], found nothing, and
    returned FALSE — no download, no relaunch, no error, nothing on screen.

Three silent steps. These tests make each one say what is true: the published
version is per-platform, a platform with no asset is publishing nothing, and
an install with no asset to install RAISES instead of returning quietly.
"""
import json
import os
import shutil
import subprocess
import sys
import textwrap
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(REPO))
os.environ.setdefault("VULCAN_ENV", "dev")

from neo.web.tests.test_device_identity import (  # noqa: E402,F401
    ALEX, _login, app, client, env,
)

WIN_ONLY = {"version": "0.6.3", "win": {"x64": "/static/desktop/Echo-0.6.3-win-x64.tgz"}}
BOTH = {
    "version": "0.6.3",
    "mac": {"version": "0.5.1",
            "arm64": "/static/desktop/Echo-0.5.1-arm64.tgz",
            "x64": "/static/desktop/Echo-0.5.1-x64.tgz"},
    "win": {"version": "0.6.3", "x64": "/static/desktop/Echo-0.6.3-win-x64.tgz"},
}


@pytest.fixture
def publish(monkeypatch, tmp_path):
    """Pin the served manifest without touching the real one (a deploy
    artifact that is not in the repo)."""
    from neo.core import devices as dv

    def _publish(manifest: dict | None):
        path = tmp_path / "manifest.json"
        if manifest is None:
            if path.exists():
                path.unlink()
        else:
            path.write_text(json.dumps(manifest))
        monkeypatch.setattr(dv, "DESKTOP_MANIFEST", path)

    _publish(WIN_ONLY)
    return _publish


# --- the server's side ---------------------------------------------------------

def test_a_windows_only_release_leaves_macs_alone(env, publish):
    from neo.core import devices as dv

    assert dv.latest_app_version("darwin", "arm64") is None
    assert dv.latest_app_version("darwin", "x64") is None
    assert dv.latest_app_version("win32", "x64") == "0.6.3"
    # THE regression: Alex's mini, 0.4.0, told it was behind 0.6.3.
    assert dv.update_available_for("0.4.0", dv.latest_app_version("darwin", "arm64")) is False
    assert dv.update_available_for("0.6.2", dv.latest_app_version("win32", "x64")) is True


def test_each_platform_reports_its_own_published_version(env, publish):
    from neo.core import devices as dv

    publish(BOTH)
    assert dv.latest_app_version("darwin", "arm64") == "0.5.1"
    assert dv.latest_app_version("win32", "x64") == "0.6.3"
    # A Mac on 0.5.1 is current even though the manifest's top-level says 0.6.3.
    assert dv.update_available_for("0.5.1", dv.latest_app_version("darwin", "arm64")) is False


def test_an_arch_with_no_asset_is_not_published(env, publish):
    from neo.core import devices as dv

    publish({"version": "0.7.0", "mac": {"arm64": "/static/desktop/Echo-0.7.0-arm64.tgz"}})
    assert dv.latest_app_version("darwin", "arm64") == "0.7.0"
    assert dv.latest_app_version("darwin", "x64") is None


def test_a_platformless_manifest_keeps_its_old_meaning(env, publish):
    """Back-compat: the section-less shape, and the no-platform call a
    publish log makes, still mean 'what this server published'."""
    from neo.core import devices as dv

    publish({"version": "0.6.3"})
    assert dv.latest_app_version() == "0.6.3"
    assert dv.latest_app_version("darwin", "arm64") is None


def test_the_row_a_mac_sees_offers_nothing(client, app, env, publish):
    _login(client, app, ALEX, role="super_admin")
    tok = client.post("/api/desktop/pair", json={"label": "mini"}).json()["token"]
    client.post("/api/desktop/register",
                json={"secret": tok, "cdp_url": "https://t.example/cdp", "label": "mini",
                      "version": "0.4.0", "platform": "darwin", "arch": "arm64"})
    dev = client.get("/api/desktop/status").json()["devices"][0]
    assert dev["update_available"] is False
    assert dev["latest_version"] is None


def test_the_tap_is_refused_instead_of_queueing_a_no_op(client, app, env, publish):
    """Before: 200 + 'queued', the Mac got the command, and the install died
    in silence. The honest answer is that nothing is published for it."""
    _login(client, app, ALEX, role="super_admin")
    tok = client.post("/api/desktop/pair", json={"label": "mini"}).json()["token"]
    client.post("/api/desktop/register",
                json={"secret": tok, "cdp_url": "https://t.example/cdp", "label": "mini",
                      "version": "0.4.0", "platform": "darwin", "arch": "arm64"})

    r = client.post("/api/desktop/devices/mini/update")
    assert r.status_code == 409
    assert r.json()["error"] == "no_published_build"
    beat = client.post("/api/desktop/register",
                       json={"secret": tok, "cdp_url": "https://t.example/cdp",
                             "label": "mini", "version": "0.4.0",
                             "platform": "darwin", "arch": "arm64"}).json()
    assert "update_now" not in beat


def test_a_windows_box_still_updates_from_the_same_manifest(client, app, env, publish):
    _login(client, app, ALEX, role="super_admin")
    tok = client.post("/api/desktop/pair", json={"label": "VM"}).json()["token"]
    body = {"secret": tok, "cdp_url": "https://t.example/cdp", "label": "VM",
            "version": "0.6.2", "platform": "win32", "arch": "x64"}
    client.post("/api/desktop/register", json=body)
    dev = client.get("/api/desktop/status").json()["devices"][0]
    assert dev["update_available"] is True and dev["latest_version"] == "0.6.3"
    assert client.post("/api/desktop/devices/VM/update").status_code == 200
    assert client.post("/api/desktop/register",
                       json=body).json()["update_now"]["version"] == "0.6.3"


# --- the app's side (the real updater.js, under node) --------------------------

UPDATER_JS = REPO / "desktop" / "updater.js"

node_only = pytest.mark.skipif(
    shutil.which("node") is None or not UPDATER_JS.exists(),
    reason="node (or desktop/updater.js) not available",
)

HARNESS = """
const Module = require('module');
const origLoad = Module._load;
const electronStub = {
  app: { getVersion: () => '0.4.0', relaunch: () => {}, exit: () => {} },
  BrowserWindow: { getAllWindows: () => [] }
};
Module._load = function (request) {
  if (request === 'electron') return electronStub;
  return origLoad.apply(this, arguments);
};
const updater = require(process.env.UPDATER_JS);
const out = {};
"""


def _node(body: str, tmp_path: Path) -> dict:
    script = (HARNESS + "(async () => {\n"
              + textwrap.indent(textwrap.dedent(body), "  ")
              + "\n  console.log(JSON.stringify(out));\n"
              + "})().catch((e) => { console.error(e); process.exit(1); });\n")
    res = subprocess.run(["node", "-e", script], capture_output=True, text=True,
                         timeout=60,
                         env={"UPDATER_JS": str(UPDATER_JS), "HOME": str(tmp_path),
                              "PATH": f"{Path(shutil.which('node')).parent}:/usr/bin:/bin"})
    assert res.returncode == 0, res.stderr
    return json.loads(res.stdout.strip().splitlines()[-1])


@node_only
def test_the_app_names_the_missing_build_instead_of_going_quiet(tmp_path: Path) -> None:
    out = _node(
        """
        const winOnly = %s;
        out.mac = updater.resolveUpdate(winOnly, '0.4.0', 'darwin', 'arm64');
        out.win = updater.resolveUpdate(winOnly, '0.6.2', 'win32', 'x64');
        // The half-published case: a mac section that forgot Intel.
        const noIntel = { version: '0.7.0', mac: { arm64: '/static/desktop/a.tgz' } };
        out.intel = updater.resolveUpdate(noIntel, '0.4.0', 'darwin', 'x64');
        out.silicon = updater.resolveUpdate(noIntel, '0.4.0', 'darwin', 'arm64');
        """ % json.dumps(WIN_ONLY),
        tmp_path,
    )
    # No mac section at all: nothing is published for a Mac, so there is no
    # update — THE fix for the dialog that offered 0.6.3 to a 0.4.0 mini.
    assert out["mac"]["version"] is None and "url" not in out["mac"]
    assert out["win"]["url"].endswith("Echo-0.6.3-win-x64.tgz")
    # A version published for your platform but not your arch is the case
    # that must never be silent: the app can name it in the error box.
    assert "darwin/x64" in out["intel"]["reason"] and "0.7.0" in out["intel"]["reason"]
    assert "url" not in out["intel"]
    assert out["silicon"]["url"].endswith("a.tgz")


@node_only
def test_the_app_reads_its_own_platforms_version(tmp_path: Path) -> None:
    out = _node(
        """
        const both = %s;
        out.mac = updater.versionFor(both, 'darwin');
        out.win = updater.versionFor(both, 'win32');
        out.macUpToDate = updater.resolveUpdate(both, '0.5.1', 'darwin', 'arm64');
        out.macBehind = updater.resolveUpdate(both, '0.4.0', 'darwin', 'arm64');
        """ % json.dumps(BOTH),
        tmp_path,
    )
    assert out["mac"] == "0.5.1" and out["win"] == "0.6.3"
    assert out["macUpToDate"]["version"] is None, "0.5.1 IS the mac build"
    assert out["macBehind"]["url"].endswith("Echo-0.5.1-arm64.tgz")


@node_only
def test_a_section_the_manifest_does_not_have_publishes_nothing(tmp_path: Path) -> None:
    out = _node(
        """
        out.v = updater.versionFor({ version: '0.6.3', win: { x64: '/w.tgz' } }, 'darwin');
        out.legacy = updater.versionFor({ version: '0.6.3' }, 'darwin');
        """,
        tmp_path,
    )
    assert out["v"] is None and out["legacy"] is None
