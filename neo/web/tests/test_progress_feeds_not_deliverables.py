"""Progress-card feeds are plumbing, never "Files from this turn".

A thread listed eight ``progress-job-*.json`` links as
deliverables under the turn's reply. The progress card polls those files; the
person never needs to open them.
"""
from __future__ import annotations

import json
import sys
from pathlib import Path
from types import SimpleNamespace

REPO_ROOT = Path(__file__).resolve().parent.parent.parent.parent
for p in (str(REPO_ROOT),):
    if p not in sys.path:
        sys.path.insert(0, p)

import neo.web.session_worker as sw


class FakeStore:
    def __init__(self):
        self.messages: list[dict] = []

    def append_vulcan_message(self, **kw) -> int:
        self.messages.append(dict(kw))
        return len(self.messages)

    def get_vulcan_draft(self, task_number, draft_id):
        return None

    def bodies(self) -> str:
        return "\n".join(m.get("body", "") or "" for m in self.messages)


def _worker(tmp_path, store, monkeypatch):
    w = sw.SessionWorker(store=store, manager=SimpleNamespace(),
                         sock_path=str(tmp_path / "x.sock"))
    ws = tmp_path / "thread-web-abc"
    (ws / "attachments").mkdir(parents=True)
    monkeypatch.setattr(w, "_es", SimpleNamespace(_workspace_for=lambda task: ws))
    return w, ws / "attachments"


def test_detach_auto_feeds_never_post(tmp_path, monkeypatch):
    store = FakeStore()
    w, adir = _worker(tmp_path, store, monkeypatch)
    for i in range(3):
        (adir / f"progress-job-sweep{i}.json").write_text(
            json.dumps({"updated": 1, "job": f"sweep{i}", "stages": []}))
    w._post_unshared_attachments({"task_number": 7}, {}, ["started"])
    assert "progress-job-" not in store.bodies()
    assert store.messages == []


def test_a_custom_named_feed_is_recognised_by_its_shape(tmp_path, monkeypatch):
    store = FakeStore()
    w, adir = _worker(tmp_path, store, monkeypatch)
    (adir / "parity.json").write_text(json.dumps(
        {"updated": 1, "headline": "2 of 3 hosts", "stages": [{"label": "sh-0"}]}))
    w._post_unshared_attachments({"task_number": 7}, {}, ["started"])
    assert store.messages == []


def test_real_files_next_to_a_feed_still_post(tmp_path, monkeypatch):
    store = FakeStore()
    w, adir = _worker(tmp_path, store, monkeypatch)
    (adir / "progress-job-x.json").write_text("{}")
    (adir / "report.csv").write_text("a,b\n")
    (adir / "results.json").write_text(json.dumps({"rows": [1, 2]}))
    w._post_unshared_attachments({"task_number": 7}, {}, ["here"])
    body = store.bodies()
    assert "[report.csv](/api/tasks/7/attachments/report.csv)" in body
    assert "[results.json](/api/tasks/7/attachments/results.json)" in body
    assert "progress-job-x.json" not in body


def test_unreadable_json_is_not_mistaken_for_a_feed(tmp_path):
    p = tmp_path / "broken.json"
    p.write_text("{not json")
    assert sw._is_progress_feed(p) is False
