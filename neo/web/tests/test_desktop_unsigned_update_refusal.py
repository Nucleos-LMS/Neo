"""A desktop build with no pinned update key refuses to install
an update unless it was built (or launched) to allow unsigned updates."""
from __future__ import annotations

import json
import shutil
import subprocess
import textwrap
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[3]
DESK = REPO / "desktop"
UPDATER_JS = DESK / "updater.js"
PUBLISH = REPO / "tools" / "publish_desktop.sh"

pytestmark = pytest.mark.skipif(shutil.which("node") is None or not UPDATER_JS.exists(),
                                reason="node (or desktop/updater.js) not available")

HARNESS = """
const Module = require('module');
const origLoad = Module._load;
Module._load = function (request) {
  if (request === 'electron') return { app: { getVersion: () => '0.4.0' }, BrowserWindow: { getAllWindows: () => [] } };
  return origLoad.apply(this, arguments);
};
const updater = require(process.env.UPDATER_JS);
const out = {};
try { out.ok = updater.assertUpdateTrusted(); } catch (e) { out.err = String(e.message); }
out.allowed = updater.unsignedUpdatesAllowed();
console.log(JSON.stringify(out));
"""


def _copy(tmp_path: Path, *, policy=None, pem=False) -> Path:
    d = tmp_path / "desk"
    d.mkdir()
    for f in DESK.glob("*.js"):
        shutil.copy(f, d / f.name)
    shutil.copy(DESK / "package.json", d / "package.json")
    if policy is not None:
        (d / "update-policy.json").write_text(policy)
    if pem:
        (d / "update_pubkey.pem").write_text(
            "-----BEGIN PUBLIC KEY-----\nMCowBQYDK2VwAyEAGb9ECWmEzf6FQbrBZ9w7lshQhqowtrbLDFw4rXAxZuE=\n-----END PUBLIC KEY-----\n")
    return d / "updater.js"


def _run(updater: Path, tmp_path: Path, env=None) -> dict:
    e = {"UPDATER_JS": str(updater), "HOME": str(tmp_path), "PATH": f"{Path(shutil.which('node')).parent}:/usr/bin:/bin"}
    e.update(env or {})
    r = subprocess.run(["node", "-e", HARNESS], capture_output=True, text=True, timeout=60, env=e)
    assert r.returncode == 0, r.stderr
    return json.loads(r.stdout.strip().splitlines()[-1])


def test_no_key_no_opt_in_refuses(tmp_path):
    out = _run(_copy(tmp_path), tmp_path)
    assert out["err"] == "update available but unsigned; signing key not pinned"
    assert out["allowed"] is False


@pytest.mark.parametrize("policy", ['{"allowUnsigned": false}', '{"allowUnsigned": "yes"}', "not json", "{}"])
def test_bad_or_false_policy_refuses(tmp_path, policy):
    assert "unsigned" in _run(_copy(tmp_path, policy=policy), tmp_path)["err"]


def test_build_stamp_opts_in(tmp_path):
    assert _run(_copy(tmp_path, policy='{"allowUnsigned": true}'), tmp_path)["ok"] is True


def test_env_opts_in_only_with_exactly_1(tmp_path):
    u = _copy(tmp_path)
    assert _run(u, tmp_path, {"NEO_DESKTOP_ALLOW_UNSIGNED_UPDATES": "1"})["ok"] is True
    assert "err" in _run(u, tmp_path, {"NEO_DESKTOP_ALLOW_UNSIGNED_UPDATES": "true"})


def test_pinned_key_needs_no_opt_in(tmp_path):
    # fetchManifest has already verified the signature when a key is pinned.
    assert _run(_copy(tmp_path, pem=True), tmp_path)["ok"] is True


def test_install_checks_trust_before_downloading():
    src = UPDATER_JS.read_text()
    body = src[src.index("async function installUpdate("):]
    assert body.index("assertUpdateTrusted()") < body.index("await downloadTo(")


def test_publish_policy_block():
    src = PUBLISH.read_text()
    blk = src[src.index("# ---- Unsigned-update policy"):src.index("# ---- macOS signing")]
    # Always cleared first, so a neutral run after a per-instance one is clean.
    assert 0 <= blk.index('rm -f "$DESK/update-policy.json"') < blk.index("if [")
    assert '"$NEUTRAL" != 1 ] && [ "${NEO_DESKTOP_ALLOW_UNSIGNED_UPDATES:-}" = 1' in blk
    assert "exit 1" in blk
    # And the stamp is what updater.js reads.
    assert "update-policy.json" in UPDATER_JS.read_text()


def test_publish_stamp_logic_end_to_end(tmp_path):
    """Run just the policy block in bash against a scratch DESK."""
    src = PUBLISH.read_text()
    blk = src[src.index("# ---- Unsigned-update policy"):src.index("# ---- macOS signing")]

    def run(neutral, opt, pem=False, stale=True):
        d = tmp_path / f"d{neutral}{opt}{pem}"
        d.mkdir(exist_ok=True)
        if stale:
            (d / "update-policy.json").write_text('{"allowUnsigned": true}')
        if pem:
            (d / "update_pubkey.pem").write_text("k")
        script = f'set -euo pipefail\nDESK="{d}"\nNEUTRAL={neutral}\n' + blk + '\necho OK\n'
        env = {"PATH": "/usr/bin:/bin"}
        if opt is not None:
            env["NEO_DESKTOP_ALLOW_UNSIGNED_UPDATES"] = opt
        r = subprocess.run(["bash", "-c", script], capture_output=True, text=True, env=env)
        return r.returncode, (d / "update-policy.json").exists()

    assert run(1, "1") == (0, False)          # a public build never opts in
    assert run(0, "1") == (0, True)           # the fleet build does, when asked
    assert run(0, None)[0] == 1               # unpinned + no opt-in: refused
    assert run(0, None, pem=True) == (0, False)
