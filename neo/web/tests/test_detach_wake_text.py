"""Detach wake texts move the work forward, not just report it.

A check-in must start any unblocked work, not only report progress. Both wake texts (the fallback check-in and the
finish wake) must send the turn to NOTES.md's open items and tell it to
launch the next unblocked one.

Paths are relative to this file: the gate runs this in a detached worktree.
"""
from __future__ import annotations

import importlib.util
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[3]


def _detach():
    spec = importlib.util.spec_from_file_location("detach_under_test", ROOT / "tools" / "detach.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


@pytest.mark.parametrize("which", ["checkin", "done_ok", "done_fail"])
def test_every_wake_launches_the_next_unblocked_milestone(which, tmp_path):
    d = _detach()
    jd = tmp_path / ".echo-jobs" / "build"
    text = {
        "checkin": lambda: d._checkin_text("build", jd),
        "done_ok": lambda: d._done_text("build", jd, 0),
        "done_fail": lambda: d._done_text("build", jd, 1),
    }[which]()
    assert f"{tmp_path}/NOTES.md" in text, text
    assert "unblocked" in text and "LAUNCH it now" in text, text
    assert "status-only reply while unblocked work waits is a defect" in text, text
    # the original duties are still there
    assert ("report" in text) and ("build" in text)


def test_web_prompt_says_never_idle():
    from neo.core import shared_prompts as sp
    p = " ".join(sp.WEB_OUTPUT_POLICY.split())  # wrap-insensitive
    assert "NEVER IDLE" in p and "LAUNCH it in THAT turn" in p
    assert "status-only check-in while unblocked work waits" in p
    assert "an apology alone" in p
