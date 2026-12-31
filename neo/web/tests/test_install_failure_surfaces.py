"""An install-time failure that used to be silent (first outside install):
a missing claude binary posts its reason into the thread."""
from __future__ import annotations

import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[3]
for p in (str(ROOT),):
    if p not in sys.path:
        sys.path.insert(0, p)

from neo.web.routes import tasks as task_routes  # noqa: E402


class _Store:
    def __init__(self, fail=False):
        self.msgs, self.updates, self.fail = [], [], fail

    def append_vulcan_message(self, **kw):
        if self.fail:
            raise RuntimeError("db locked")
        self.msgs.append(kw)

    def update_task(self, n, **kw):
        self.updates.append((n, kw))


def test_missing_claude_posts_once_and_closes_the_turn():
    s = _Store()
    err = "claude binary not found: [Errno 2] — tried CLAUDE_BIN: unset; /srv/x missing"
    assert task_routes._post_spawn_failure(s, 7, err) is True
    assert len(s.msgs) == 1 and s.msgs[0]["task_number"] == 7
    body = s.msgs[0]["body"]
    assert "Claude program isn't installed" in body
    assert "/srv/x" not in body and "uid=" not in body     # no server paths in the thread
    assert s.updates == [(7, {"status": "done", "now": s.updates[0][1]["now"]})]


def test_no_ai_account_posts_once_and_closes_the_turn(monkeypatch, tmp_path):
    """The runner's REAL refusal, not a copied string: a server with no key
    and no seat says so in the thread instead of "Working on it…" forever."""
    from neo.core import runner, spawn_options as so
    monkeypatch.setattr(so, "auth_env", lambda *a, **k: so._refused(
        {}, so.REFUSE_NO_ORG_KEY, requester="alex@example.com",
        system_job=None, transport=so.TRANSPORT_CLI))
    res = runner.run_claude("hi", tmp_path, requester="alex@example.com")
    s = _Store()
    assert task_routes._post_spawn_failure(s, 7, res.error) is True
    assert len(s.msgs) == 1
    assert "no AI account" in s.msgs[0]["body"]
    assert "/app/settings/seat" in s.msgs[0]["body"]
    assert "/app/settings/models" in s.msgs[0]["body"]     # where the org key goes
    assert s.updates[-1][1]["status"] == "done"


@pytest.mark.parametrize("err", [None, "", "timeout after 600s", "rate limited",
                                 "no authorized Claude credential for this turn (store_unavailable)",
                                 "no authorized Claude credential for this turn (seat_unreadable)",
                                 "error: claude binary not found later"])
def test_other_failures_keep_their_retry_path(err):
    s = _Store()
    assert task_routes._post_spawn_failure(s, 7, err) is False
    assert s.msgs == [] and s.updates == []


def test_spawn_failure_notice_never_raises():
    assert task_routes._post_spawn_failure(_Store(fail=True), 7,
                                           "claude binary not found: x") is False


def test_an_undelivered_turn_with_no_claude_reaches_the_thread(monkeypatch, tmp_path):
    """The wire, not just the helper: _execute_neo_turn's undelivered branch
    hands the runner's error to _post_spawn_failure."""
    class _Result:
        final_text = ""
        error = "claude binary not found: [Errno 2] — tried CLAUDE_BIN: unset"

    class _FakeRunner:
        @staticmethod
        def run(**kw):
            return _Result()

    monkeypatch.setattr(task_routes, "_runner_module", lambda: _FakeRunner)
    monkeypatch.setattr(task_routes, "_resolve_workspace", lambda t: tmp_path)
    monkeypatch.setattr(task_routes, "_build_context_prompt", lambda s, n, p: p)
    monkeypatch.setattr(task_routes, "_resolve_claude_env", lambda: None)
    monkeypatch.setattr(task_routes, "_deliver_neo_reply", lambda *a, **k: False)
    s = _Store()
    task_routes._execute_neo_turn(
        s, {"task_number": 12, "owner_email": "alex@example.com", "thread_ts": None},
        "hello")
    assert [m["task_number"] for m in s.msgs] == [12]
    assert s.updates and s.updates[-1][1]["status"] == "done"
