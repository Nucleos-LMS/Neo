"""A shipped script or unit must not call a file the release leaves out.

Tools/postdeploy_smoke.sh (shipped, wired into the slack and voice
units) called tools/preflight_smoke.sh, which neo/release/EXCLUDE dropped, so
every post-start check reported FAILED on the installed copy. This test applies
the real artifact exclude rules to the git tree and fails on any such gap.

Known, understood gaps go in KNOWN_GAPS with a reason; a new gap fails.
"""
from __future__ import annotations

import re
import subprocess
import sys
from pathlib import Path

_REPO = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(_REPO / "tools"))
import neo_release  # noqa: E402

# (caller, callee): why it is accepted today.
KNOWN_GAPS = {
    ("neo/install/units/optional/neo-voice-tunnel.service", "tools/voice_tunnel_run.sh"):
        "EXCLUDE drops the org's Twilio tunnel script; install.sh step_units "
        "skips the unit when the script is absent (test_install_skips_voice_tunnel_without_script)",
    ("tools/preflight_smoke.sh", "tools/journeys/run_all.py"):
        "step h; the script skips it with a message when the file is absent",
    ("tools/preflight_smoke.sh", "neo/tests/test_workspace_guard.py"):
        "step i; the script skips it with a message when the file is absent",
    ("tools/deploy_spa.sh", "tools/smoke/run.sh"):
        "deploy_spa.sh builds the SPA from web/src, which is not shipped either",
}

_SH_REF = re.compile(
    r'(\$\{?SCRIPT_DIR\}?|\$\{?REPO\}?|\$\{?NEO_HOME\}?|@NEO_HOME@)/'
    r'([A-Za-z0-9_./-]+\.(?:sh|py|conf|json|service))')
_SKIP_PREFIX = ("neo/tests/", "tests/")


def _tracked() -> list[str]:
    out = subprocess.run(["git", "ls-files"], cwd=_REPO, capture_output=True,
                         text=True, check=True).stdout
    return [f for f in out.splitlines() if f]


def _shipped_set() -> set[str]:
    pats = neo_release.load_excludes(profile="artifact")
    return {f for f in _tracked() if not neo_release.is_excluded(f, pats)}


def _callers(shipped: set[str]):
    for f in sorted(shipped):
        if f.startswith(_SKIP_PREFIX) or "/tests/" in f:
            continue
        if f.startswith("tools/") and f.endswith(".sh") or (
                f.startswith("neo/install/") and f.endswith((".sh", ".service", ".timer", ".path"))):
            yield f


def find_gaps(shipped: set[str], tracked: set[str], read) -> list[tuple[str, str]]:
    gaps = []
    for caller in _callers(shipped):
        here = caller.rsplit("/", 1)[0] if "/" in caller else ""
        refs = set()
        for base, name in _SH_REF.findall(read(caller)):
            # $SCRIPT_DIR is the caller's own directory; the rest are tree root.
            refs.add(f"{here}/{name}" if "SCRIPT_DIR" in base else name)
        for rel in sorted(refs):
            # Only a gap when the callee exists in the repo but is not shipped.
            if rel in tracked and rel not in shipped:
                gaps.append((caller, rel))
    return gaps


def test_shipped_scripts_only_call_shipped_files():
    shipped = _shipped_set()
    gaps = find_gaps(shipped, set(_tracked()), lambda f: (_REPO / f).read_text(errors="replace"))
    new = [g for g in gaps if g not in KNOWN_GAPS]
    assert not new, ("shipped file(s) call a path that neo/release/EXCLUDE* drops from the "
                     f"release: {new}. Ship the callee or stop shipping the caller.")


def test_known_gaps_are_still_real():
    shipped = _shipped_set()
    tracked = set(_tracked())
    gaps = set(find_gaps(shipped, tracked, lambda f: (_REPO / f).read_text(errors="replace")))
    # A gap needs the callee to exist in this tree; a tree that does not carry the
    # excluded file at all (the public copy) has nothing to be stale about.
    stale = [k for k in KNOWN_GAPS if k not in gaps and k[1] in tracked]
    assert not stale, f"KNOWN_GAPS entries no longer apply, delete them: {stale}"


def test_detector_fails_on_the_original_bug():
    # The exact shape of the bug, on a synthetic tree.
    shipped = {"tools/postdeploy_smoke.sh"}
    tracked = shipped | {"tools/preflight_smoke.sh"}
    src = 'if "$SCRIPT_DIR/preflight_smoke.sh"; then :; fi\n'
    assert find_gaps(shipped, tracked, lambda f: src) == [
        ("tools/postdeploy_smoke.sh", "tools/preflight_smoke.sh")]
    # ...and is quiet once the callee ships.
    assert find_gaps(tracked, tracked, lambda f: src) == []


def test_postdeploy_says_could_not_run_when_check_script_missing(tmp_path):
    tools = tmp_path / "tools"
    tools.mkdir()
    for n in ("postdeploy_smoke.sh", "tree_drift.py", "claude_parity.py", "neo_promote.py"):
        (tools / n).write_text((_REPO / "tools" / n).read_text())
    log = tmp_path / "pd.log"
    r = subprocess.run(["bash", str(tools / "postdeploy_smoke.sh"), "neo-slack.service"],
                       capture_output=True, text=True, timeout=60,
                       env={"PATH": "/usr/bin:/bin", "POSTDEPLOY_SETTLE_SECS": "0",
                            "POSTDEPLOY_AUDIT_LOG": str(log), "NEO_DATA": str(tmp_path / "d")})
    assert r.returncode == 0
    assert "COULD NOT RUN" in r.stderr and "FAILED" not in r.stderr
    assert "COULD NOT RUN" in log.read_text() and "FAILED" not in log.read_text()


def test_preflight_skips_steps_whose_files_are_not_shipped(tmp_path):
    (tmp_path / "tools").mkdir()
    r = subprocess.run(["bash", str(_REPO / "tools" / "preflight_smoke.sh")],
                       capture_output=True, text=True, timeout=60,
                       env={"PATH": "/usr/bin:/bin", "PREFLIGHT_STEPS": "hi",
                            "PREFLIGHT_REPO": str(tmp_path), "PREFLIGHT_CRED_DIR": str(tmp_path)})
    assert r.returncode == 0, r.stdout + r.stderr
    assert "skipping" in r.stdout and "PREFLIGHT PASSED" in r.stdout


def test_install_skips_voice_tunnel_without_script():
    # The unit ships, its ExecStart script does not: install.sh must not
    # render/enable it (Restart=always would crash-loop it forever).
    unit = (_REPO / "neo/install/units/optional/neo-voice-tunnel.service").read_text()
    assert "@NEO_HOME@/tools/voice_tunnel_run.sh" in unit
    inst = (_REPO / "neo/install/install.sh").read_text()
    guard = inst.index('[ "$u" = neo-voice-tunnel.service ] && [ ! -f "$INSTALL_SRC/../../tools/voice_tunnel_run.sh" ]')
    render = inst.index('render_unit "$INSTALL_SRC/units/optional/$u"')
    assert guard < render and "continue" in inst[guard:render]
    # the path the guard tests is where the artifact keeps tools/
    assert (_REPO / "neo/install/install.sh").parent.parent.parent == _REPO
