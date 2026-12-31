"""The pane's "I'm signed in" tap ("does nothing").

Server half: a capture that raises must come back as a visible error, not
kill the input loop; and a successful save posts into the thread AS THE
REQUESTER who tapped it, reporting whether the post landed so the pane can
say so.
"""
from __future__ import annotations

import asyncio
import sys
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parents[3]))

import neo.web.routes.browser_session as bs  # noqa: E402
import neo.web.routes.tasks as tasks_mod  # noqa: E402


class _SB:
    PLATFORMS = {"apple_developer": {"label": "Apple Developer",
                                     "login_url": "https://idmsa.apple.com/"}}

    def __init__(self):
        self.calls = []

    def save_session_cookies(self, platform, cookies, **kw):
        self.calls.append((platform, cookies, kw))
        return {"ok": True, "saved": [c["name"] for c in cookies]}


class _Ctx:
    def __init__(self, boom: Exception | None = None):
        self.boom = boom

    async def storage_state(self):
        if self.boom:
            raise self.boom
        return {"cookies": [{"name": "myacinfo", "value": "v"}], "origins": []}


def test_capture_error_is_reported_not_raised():
    sb = _SB()
    out = asyncio.run(bs._capture_save(_Ctx(TimeoutError("cdp")), "apple_developer",
                                       sb, "avery@org7.example", True))
    assert out["ok"] is False
    assert out["error"] == "capture_failed"
    assert "TimeoutError" in out["msg"]
    assert sb.calls == []


def test_capture_force_skips_the_hint_and_saves_for_the_requester(monkeypatch):
    async def _never(*a, **k):  # the forced path must not run the probe
        raise AssertionError("hint must not run when forced")
    monkeypatch.setattr(bs, "_logged_in_hint", _never)
    sb = _SB()
    out = asyncio.run(bs._capture_save(_Ctx(), "apple_developer", sb,
                                       "staff26@example.com", True))
    assert out == {"ok": True, "saved": ["myacinfo"]}
    _, _, kw = sb.calls[0]
    assert kw["user"] == "staff26@example.com" and kw["force"] is True
    assert kw["logged_in_hint"] is None


class _Store:
    def __init__(self, task):
        self._task = task

    def get_task(self, n):
        return self._task if self._task and n == self._task["task_number"] else None


def test_resume_posts_as_the_requester_and_reports_it(monkeypatch):
    seen = {}

    def _fake(**kw):
        seen.update(kw)
        return {"user_message_id": 1, "echo_message_id": None}
    monkeypatch.setattr(tasks_mod, "_run_composer_message", _fake)
    task = {"task_number": 4050, "owner_email": "avery@org7.example"}
    app = SimpleNamespace(state=SimpleNamespace(store=_Store(task)))
    assert bs._auto_resume_task(app, "Apple Developer", 4050,
                                "staff26@example.com") is True
    assert seen["author"] == "reminder"
    assert seen["principal"] == "staff26@example.com"
    assert seen["task"] is task
    assert seen["body"].startswith("I'm signed in to Apple Developer")


def test_resume_failure_is_reported(monkeypatch):
    def _boom(**kw):
        raise RuntimeError("db locked")
    monkeypatch.setattr(tasks_mod, "_run_composer_message", _boom)
    app = SimpleNamespace(state=SimpleNamespace(
        store=_Store({"task_number": 4050, "owner_email": "avery@org7.example"})))
    assert bs._auto_resume_task(app, "Apple Developer", 4050, "avery@org7.example") is False
    missing = SimpleNamespace(state=SimpleNamespace(store=_Store(None)))
    assert bs._auto_resume_task(missing, "Apple Developer", 4050) is False


def test_save_branch_reports_the_post_and_never_drops_a_web_tap():
    """Source pin on the loop's save branch (it lives inside _run_session's
    closure): it goes through _capture_save, sends the post outcome to the
    pane, and a tap on a plain web pane is answered instead of ignored."""
    src = Path(bs.__file__).read_text()
    branch = src[src.index('if t == "save" and web:'):src.index('elif t == "reload":')]
    assert "_capture_save(" in branch
    assert '"posted": posted' in branch
    web = branch[:branch.index('if t == "save":')]
    assert "send_text" in web, "a web-pane save must answer, not silently continue"
    assert "requester)" in branch.split("_auto_resume_task")[1][:120]
