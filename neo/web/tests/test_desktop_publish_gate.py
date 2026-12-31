"""The promotion gate refuses a desktop/** change that installed apps would
never receive (audit #8 / systemic #3).

Installed desktop apps update only when a NEW version is published
(tools/publish_desktop.sh writes neo/web/static/desktop/manifest.json from
desktop/package.json's version). A branch that changed desktop runtime code
without bumping that version merged, restarted the server, and reached no
Mac: once, the published manifest was still 0.9.4 from 12-15 while
13 desktop files (the updater among them) had merged after it.

So a candidate that touches desktop runtime files must (a) raise
desktop/package.json's version over the deploy commit's AND (b) carry a
``Desktop-Publish:`` trailer saying how it reaches devices. A change that
genuinely ships nothing (build tooling) says ``Desktop-Publish: none <why>``
and skips the bump, on the record. Tests, docs and fixtures under desktop/
are exempt.

Paths are relative to __file__ (the gate runs this in a detached worktree).
"""
from __future__ import annotations

import importlib
import json
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(ROOT / "tools"))

DEPLOY, SHA = "d" * 40, "c" * 40


@pytest.fixture()
def ep(tmp_path, monkeypatch):
    monkeypatch.setenv("NEO_STATE_DB", str(tmp_path / "promote.db"))
    monkeypatch.setenv("ECHO_PROMOTE_LOG", str(tmp_path / "promotions.jsonl"))
    import neo_promote
    importlib.reload(neo_promote)
    return neo_promote


def _wire(ep, monkeypatch, *, files, old="0.9.4", new="0.9.4", bodies=("fix",)):
    commits = [f"{i:040x}" for i in range(1, len(bodies) + 1)]
    body_of = dict(zip(commits, bodies))

    def fake_git(*args, **kw):
        if args[:1] == ("diff",) and "--name-only" in args:
            return "\n".join(files)
        if args[:1] == ("show",):
            ref = args[-1]
            ver = old if ref.startswith(DEPLOY) else new
            if ver is None:
                return ""
            return json.dumps({"name": "neo-desktop", "version": ver})
        if args[:2] == ("log", "-1"):
            return body_of[args[-1]] + "\n\nAuthorized-By: owner@example.com"
        raise AssertionError(f"unexpected git {args}")

    monkeypatch.setattr(ep, "_git", fake_git)
    return commits


def test_runtime_change_without_bump_is_refused(ep, monkeypatch):
    commits = _wire(ep, monkeypatch, files=["desktop/updater.js"])
    with pytest.raises(ep.PromotionRefused) as e:
        ep._check_desktop_published(DEPLOY, SHA, commits)
    msg = str(e.value)
    assert "desktop/updater.js" in msg and "0.9.4" in msg
    assert "Desktop-Publish:" in msg
    assert not e.value.environmental


def test_bump_without_publish_plan_is_refused(ep, monkeypatch):
    commits = _wire(ep, monkeypatch, files=["desktop/main.js", "desktop/package.json"],
                    new="0.9.5")
    with pytest.raises(ep.PromotionRefused) as e:
        ep._check_desktop_published(DEPLOY, SHA, commits)
    assert "Desktop-Publish:" in str(e.value)


def test_bump_plus_plan_passes(ep, monkeypatch):
    commits = _wire(ep, monkeypatch, files=["desktop/main.js", "desktop/package.json"],
                    new="0.9.5",
                    bodies=("Desktop 0.9.5: x\n\nDesktop-Publish: publish_desktop.sh "
                            "then neo device update on each device",))
    ep._check_desktop_published(DEPLOY, SHA, commits)


def test_plan_without_bump_is_still_refused(ep, monkeypatch):
    commits = _wire(ep, monkeypatch, files=["desktop/main.js"],
                    bodies=("x\n\nDesktop-Publish: publish_desktop.sh",))
    with pytest.raises(ep.PromotionRefused) as e:
        ep._check_desktop_published(DEPLOY, SHA, commits)
    assert "version" in str(e.value)


@pytest.mark.parametrize("new", ["0.9.3", "0.9.4", "0.9.4-rc1"])
def test_a_version_that_does_not_go_up_is_not_a_bump(ep, monkeypatch, new):
    commits = _wire(ep, monkeypatch, files=["desktop/main.js", "desktop/package.json"],
                    new=new, bodies=("x\n\nDesktop-Publish: publish",))
    with pytest.raises(ep.PromotionRefused):
        ep._check_desktop_published(DEPLOY, SHA, commits)


def test_declared_no_release_passes_without_bump(ep, monkeypatch):
    commits = _wire(ep, monkeypatch, files=["desktop/build/sign.sh"],
                    bodies=("x\n\nDesktop-Publish: none - build tooling only, "
                            "nothing installed changes",))
    ep._check_desktop_published(DEPLOY, SHA, commits)


@pytest.mark.parametrize("files", [
    ["desktop/test/updater.test.js"],
    ["desktop/README.md", "neo/web/app.py"],
    ["web/src/App.tsx"],
    [],
])
def test_tests_docs_and_non_desktop_changes_are_exempt(ep, monkeypatch, files):
    commits = _wire(ep, monkeypatch, files=files)
    ep._check_desktop_published(DEPLOY, SHA, commits)


def test_gate_is_wired_into_provenance(ep):
    src = (ROOT / "tools" / "neo_promote.py").read_text()
    body = src.split("def _check_provenance(", 1)[1].split("\ndef ", 1)[0]
    assert "_check_desktop_published(deploy, sha, commits)" in body
