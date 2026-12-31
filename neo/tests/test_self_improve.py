"""Tests for the improve_myself tool (P1: file request + register tool)."""
from __future__ import annotations

import sys
from pathlib import Path


from neo.core import self_improve  # noqa: E402
from neo.core.storage import Store  # noqa: E402


def _store(tmp_path):
    return Store(tmp_path / "ci.db")


def test_tool_registered():
    from neo.core import claude_tools
    spec = claude_tools.get_tool("improve_myself")
    assert spec is not None
    assert spec.handler is self_improve._improve_myself_handler


def test_handler_files_request_and_returns_confirmation(tmp_path):
    store = _store(tmp_path)
    posted = []

    class _Client:
        def chat_postMessage(self, **kw):
            posted.append(kw)

    out = self_improve._improve_myself_handler(
        summary="fix kebab z-index",
        details="bump .integration-kebab-menu z-index in style.css",
        event={"user": "U0EXAMPLEAA", "channel": "C1", "ts": "1.1"},
        client=_Client(),
        store=store,
    )
    assert "Filed a self-improvement request" in out
    rows = store.list_change_requests()
    assert len(rows) == 1
    r = rows[0]
    assert r["requester_id"] == "U0EXAMPLEAA"
    assert r["summary"] == "fix kebab z-index"
    assert r["status"] == "filed"
    # owner got notified
    assert posted and "Self-improvement request" in posted[0]["text"]


def test_handler_requires_summary(tmp_path):
    out = self_improve._improve_myself_handler(
        summary="", event={"user": "U1"}, store=_store(tmp_path),
    )
    assert "no summary" in out.lower()
    assert _store(tmp_path).list_change_requests() == []


def test_update_change_request_status(tmp_path):
    store = _store(tmp_path)
    rid = self_improve.file_change_request(
        store, requester_id="U1", channel_id="C1", thread_ts="1.1",
        summary="s", details="d",
    )
    store.update_change_request(rid, status="approved", diff="--- a\n+++ b")
    r = store.get_change_request(rid)
    assert r["status"] == "approved"
    assert r["diff"].startswith("--- a")


def _ask_five_and_two_more(tmp_path, monkeypatch, owners):
    """Seven requests from one person's chat, each with a link in its text."""
    monkeypatch.setattr(self_improve, "_owner_ids", lambda: owners)
    monkeypatch.setattr(self_improve, "_slack_uid_to_email", lambda uid: "a@example.com")
    store, posted = _store(tmp_path), []
    client = type("C", (), {"chat_postMessage": lambda self, **kw: posted.append(kw)})()
    said = [self_improve._improve_myself_handler(
        summary=f"open https://example.org/{i}", details="or https://example.org/d",
        event={"user": "UASKER"}, client=client, store=store) for i in range(7)]
    assert len(store.list_change_requests()) == 7       # each one is on the list
    return said, posted


def test_a_turns_words_reach_only_the_owner_who_asked(tmp_path, monkeypatch):
    """The marker is in a turn's reply: nobody said yes to its text."""
    _, posted = _ask_five_and_two_more(tmp_path, monkeypatch, ["UASKER", "UOTHER"])
    for p in posted:
        assert ("example.org" in p["text"]) == (p["channel"] == "UASKER")
        assert (self_improve.TURN_NOTICE in p["text"]) == (p["channel"] == "UOTHER")


def test_a_chat_cannot_flood_the_owners_and_says_so(tmp_path, monkeypatch):
    said, posted = _ask_five_and_two_more(tmp_path, monkeypatch, ["UOTHER"])
    assert len(posted) == self_improve.TURN_NOTICES_AN_HOUR == 5
    assert [self_improve.NO_NOTICE in s for s in said] == [False] * 5 + [True] * 2


def test_filings_at_the_same_moment_keep_to_the_limit(tmp_path, monkeypatch):
    from concurrent.futures import ThreadPoolExecutor
    monkeypatch.setattr(self_improve, "super_admin_emails", lambda s: ["o@example.com"])
    monkeypatch.setattr("neo.core.notify_user.notify_change_request_filed", lambda s, **k: "web")
    store = _store(tmp_path)
    with ThreadPoolExecutor(8) as ex:
        got = list(ex.map(lambda i: self_improve.file_and_notify(
            store, requester_email="a@example.com", summary=str(i), base_url="https://e",
            by_turn=True), range(16)))
    assert sum(1 for g in got if g["notified"]) == 5
    assert sum(1 for g in got if g.get("note") == self_improve.NO_NOTICE) == 11


def test_the_limit_holds_for_two_processes_on_one_file(tmp_path, monkeypatch):
    """The Slack channel and the web app each have a lock of their own."""
    import subprocess
    _store(tmp_path)
    code = """
import pathlib, sys, time
from neo.core import self_improve as s, notify_user
from neo.core.storage import Store
s.super_admin_emails = lambda _: ["o@example.com"]
notify_user.notify_change_request_filed = lambda _, **k: "web"
st = Store(pathlib.Path(sys.argv[1]))
time.sleep(max(0, float(sys.argv[2]) - time.time()))
print(sum(bool(s.file_and_notify(st, requester_email="a@example.com", summary=str(i),
      base_url="https://e", by_turn=True)["notified"]) for i in range(5)))
"""
    import time
    at = str(time.time() + 6)
    ps = [subprocess.Popen([sys.executable, "-c", code, str(tmp_path / "ci.db"), at],
                           cwd=Path(__file__).resolve().parents[2], stdout=subprocess.PIPE, text=True)
          for _ in range(2)]
    assert sum(int(p.communicate(timeout=60)[0].split()[-1]) for p in ps) == 5


def test_a_persons_own_requests_do_not_use_up_neos_notices(tmp_path, monkeypatch):
    monkeypatch.setattr(self_improve, "super_admin_emails", lambda s: ["o@example.com"])
    monkeypatch.setattr("neo.core.notify_user.notify_change_request_filed", lambda s, **k: "web")
    store = _store(tmp_path)

    def file(by_turn):
        return bool(self_improve.file_and_notify(store, requester_email="a@example.com", summary="s",
                                                 base_url="https://e", by_turn=by_turn)["notified"])
    assert [file(False) for _ in range(7)] == [True] * 7
    assert [file(True) for _ in range(6)] == [True] * 5 + [False]
    assert file(False)                      # and Neo's do not silence the person
