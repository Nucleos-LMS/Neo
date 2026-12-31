"""Every remote-browser run gets a live card, whether the script asked or not.

Avery: the player card showed up only when the model
remembered to build a BrowserRecorder. These tests run a PLAIN Playwright
script, with no recorder code at all, under the env a turn gets, and require
a recording on disk.
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[3]
SITE = REPO / "neo" / "core" / "autorecord_site"

PLAIN = r'''
from playwright.sync_api import sync_playwright
with sync_playwright() as p:
    b = p.chromium.launch()
    page = b.new_page()
    page.goto("data:text/html,<button id=b onclick=\"document.body.style.background='red'\">go</button><p>hi</p>")
    page.click("#b")
    page.wait_for_timeout(1200)
    page.evaluate("1+1")
    b.close()
'''

MANUAL = r'''
import sys
sys.path.insert(0, sys.argv[1])
from neo.domain.browser_recorder import BrowserRecorder
from playwright.sync_api import sync_playwright
with sync_playwright() as p:
    b = p.chromium.launch()
    page = b.new_page()
    page.goto("data:text/html,<p>one</p>")
    rec = BrowserRecorder(sys.argv[2], run_id="mine", title="mine")
    rec.attach(page)
    page.goto("data:text/html,<p>two</p>")
    page.wait_for_timeout(800)
    rec.finish()
    b.close()
'''


def _chromium_ok() -> bool:
    try:
        r = subprocess.run([sys.executable, "-c",
                            "from playwright.sync_api import sync_playwright\n"
                            "with sync_playwright() as p: p.chromium.launch().close()"],
                           capture_output=True, timeout=60)
        return r.returncode == 0
    except Exception:  # noqa: BLE001
        return False


needs_chromium = pytest.mark.skipif(not _chromium_ok(), reason="no headless chromium")


def _env(adir: Path, **extra) -> dict:
    env = {k: v for k, v in os.environ.items() if k != "PYTHONPATH"}
    env.update(PYTHONPATH=str(SITE), ECHO_AUTORECORD_ROOT=str(REPO),
               ECHO_AUTORECORD_DIR=str(adir),
               # no state.db: the card announce must fail open, not crash
               NEO_STATE_DB=str(adir / "nope.db"))
    env.update(extra)
    return env


def _run(tmp_path: Path, code: str, env: dict, *args: str):
    script = tmp_path / "s.py"
    script.write_text(code)
    return subprocess.run([sys.executable, str(script), *args], env=env,
                          capture_output=True, text=True, timeout=120, cwd=tmp_path)


@needs_chromium
def test_plain_playwright_script_is_recorded(tmp_path):
    adir = tmp_path / "attachments"
    r = _run(tmp_path, PLAIN, _env(adir))
    assert r.returncode == 0, r.stderr
    manifests = list(adir.glob("bw_auto-*.json"))
    assert len(manifests) == 1, list(adir.iterdir()) if adir.exists() else "no dir"
    m = json.loads(manifests[0].read_text())
    assert m["frames"], "no frames recorded"
    assert m["live"] is False  # finished at exit, the card stops spinning
    assert (adir / m["frames"][0]["n"]).exists()


@needs_chromium
def test_back_to_back_scripts_share_one_card(tmp_path):
    adir = tmp_path / "attachments"
    for _ in range(2):
        assert _run(tmp_path, PLAIN, _env(adir)).returncode == 0
    assert len(list(adir.glob("bw_auto-*.json"))) == 1


@needs_chromium
def test_off_switch(tmp_path):
    adir = tmp_path / "attachments"
    assert _run(tmp_path, PLAIN, _env(adir, ECHO_AUTORECORD="0")).returncode == 0
    assert not list(adir.glob("bw_auto-*.json")) if adir.exists() else True


@needs_chromium
def test_script_recorder_wins(tmp_path):
    adir = tmp_path / "attachments"
    r = _run(tmp_path, MANUAL, _env(adir), str(REPO), str(adir))
    assert r.returncode == 0, r.stderr
    assert (adir / "bw_mine.json").exists()
    autos = list(adir.glob("bw_auto-*.json"))
    # The first goto ran before the script's own recorder existed, so an auto
    # run may have started — but it must be closed, never left live.
    for a in autos:
        assert json.loads(a.read_text())["live"] is False


def test_turn_env_carries_the_bootstrap(tmp_path):
    from neo.core import engine
    env = engine._turn_env(requester=None, store=None, system_job="triage", task_number=None,
                           workspace=tmp_path)
    assert str(SITE) in env.get("PYTHONPATH", "").split(os.pathsep)
    assert env["ECHO_AUTORECORD_DIR"] == str(tmp_path / "attachments")
    assert env["ECHO_AUTORECORD_ROOT"] == str(REPO)


def test_bootstrap_never_breaks_python(tmp_path):
    """A broken root must not stop an ordinary python from starting."""
    env = _env(tmp_path, ECHO_AUTORECORD_ROOT=str(tmp_path / "missing"))
    r = subprocess.run([sys.executable, "-c", "print('ok')"], env=env,
                       capture_output=True, text=True, timeout=30)
    assert r.returncode == 0 and r.stdout.strip() == "ok", r.stderr
