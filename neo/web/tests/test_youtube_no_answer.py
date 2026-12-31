"""A video was handed to YouTube and no answer came: it may be there. The real
Google client talks to a stand-in; nothing leaves the test."""
from __future__ import annotations

import json
import time

import pytest

from neo.domain import youtube
from neo.web.tests.test_grants_borrow import ALEX, _as, app  # noqa: F401 - app is a fixture
from neo.web.tests.test_only_what_was_approved import _meta, _said
from neo.web.tests.test_shared_publishing_asks import (  # noqa: F401 - out is a fixture
    VIDEO, _card, _send, _yes, out)

CHUNK = 8 * 1024 * 1024
OK = (200, b'{"id": "v1"}')


class Google:
    """What an upload meets, step by step: the start, then each piece."""

    def __init__(self, *steps):
        self.steps, self.asked = list(steps), []

    def request(self, uri, method="GET", body=None, headers=None, **k):
        import httplib2
        self.asked.append(method)
        step = self.steps.pop(0)
        if isinstance(step, BaseException):
            raise step
        code, text = step
        return httplib2.Response({"status": code, "location": "https://up.example/1", "range": f"bytes=0-{CHUNK - 1}"}), text


def _client(google):
    from googleapiclient.discovery import build_from_document
    doc = {"rootUrl": "https://x.example/", "servicePath": "", "batchPath": "b", "name": "youtube", "version": "v3",
           "resources": {"videos": {"methods": {"insert": {
               "id": "youtube.videos.insert", "path": "videos", "httpMethod": "POST",
               "parameters": {"part": {"type": "string", "location": "query", "repeated": True}},
               "request": {"$ref": "Video"}, "response": {"$ref": "Video"}, "supportsMediaUpload": True,
               "mediaUpload": {"accept": ["video/*"], "maxSize": "128GB", "protocols": {
                   "simple": {"multipart": True, "path": "/up"},
                   "resumable": {"multipart": True, "path": "/up"}}}}}}},
           "schemas": {"Video": {"id": "Video", "type": "object", "properties": {"id": {"type": "string"}}}}}
    c = youtube.YouTubeClient.__new__(youtube.YouTubeClient)
    c._service = build_from_document(doc, http=google)
    return c


START, MORE = (200, b""), (308, b"")     # MORE: the first piece is in


@pytest.mark.parametrize("size,steps,unsure", [
    (10, [TimeoutError()], False),                      # never began
    (10, [(503, b"no")], False),
    (10, [(403, b"no")], False),
    (CHUNK + 1, [START, TimeoutError()], False),        # the last piece was never sent
    (CHUNK + 1, [START, (503, b"no")], False),
    (10, [START, TimeoutError()], True),                # all of it was sent
    (10, [START, ConnectionResetError()], True),
    (CHUNK + 1, [START, MORE, ConnectionResetError()], True),
    (10, [START, (503, b"no")], True),
    (10, [START, (408, b"no")], True),
    (10, [START, (200, b"<html>")], True),
    (10, [START, (200, b"{}")], True),
    (10, [START, (400, b"no")], False),                 # an answer, and it is no
    (10, [START, (403, b"no")], False),
])
def test_what_counts_as_no_answer(monkeypatch, tmp_path, size, steps, unsure):
    monkeypatch.setattr(youtube, "assert_can_send", lambda what: None)
    clip = tmp_path / "clip.mp4"
    clip.write_bytes(b"x" * size)
    google = Google(*steps)
    with pytest.raises(youtube.YouTubeError) as e:
        _client(google).upload_video(clip, "Invented")
    assert isinstance(e.value, youtube.YouTubeUnsure) is unsure, e.value
    assert google.steps == []


def test_a_good_answer_is_still_one(monkeypatch, tmp_path):
    monkeypatch.setattr(youtube, "assert_can_send", lambda what: None)
    (tmp_path / "clip.mp4").write_bytes(b"x")
    assert _client(Google(START, OK)).upload_video(tmp_path / "clip.mp4", "Invented")["id"] == "v1"


def _failing(monkeypatch, error):
    asked = []

    def upload(self, path, title, d="", **k):
        asked.append(title)
        raise error
    monkeypatch.setattr(youtube.YouTubeClient, "upload_video", upload)
    return asked


def test_it_is_uploaded_once_and_the_person_is_told(app, out, monkeypatch):  # noqa: F811
    asked = _failing(monkeypatch, youtube.YouTubeUnsure("timed out"))
    base, n = app.state.t_base, _card(app, VIDEO, ALEX)
    for _ in range(2):
        r = _send(app, n, ALEX)
        assert r.status_code == 409 and r.json()["error"] == "outcome_unknown", r.text
        assert "Look on YouTube first" in r.json()["detail"]
    assert len(asked) == 1 and _said(base, n).count("Look on YouTube first") == 1
    assert not _meta(base, n, "c1").get("sent")


def test_the_timer_uploads_it_once(app, out, monkeypatch):  # noqa: F811
    from neo.web.routes import tasks
    asked = _failing(monkeypatch, youtube.YouTubeUnsure("timed out"))
    base, n = app.state.t_base, _card(app, VIDEO, ALEX)
    base.schedule_draft_send(n, "c1", int(time.time()) - 5, created_by=ALEX, approved=_yes(app, n, ALEX))
    for _ in range(3):
        assert tasks.poll_scheduled_sends(app) == 0
    assert len(asked) == 1 and base.get_scheduled_draft_send(n, "c1")["status"] == "canceled"


def test_a_plain_refusal_can_be_tried_again(app, out, monkeypatch):  # noqa: F811
    n = _card(app, VIDEO, ALEX)
    with monkeypatch.context() as m:
        _failing(m, youtube.YouTubeError("no"))
        assert _send(app, n, ALEX).status_code == 502
    assert _send(app, n, ALEX).status_code == 200 and len(out[VIDEO]) == 1
    m = _meta(app.state.t_base, n, "c1")
    assert m["sent"] and "youtube_unknown" not in m


def test_a_copy_that_cannot_be_removed_does_not_undo_the_upload(app, out, monkeypatch):  # noqa: F811
    """The video is there; only Neo's own copy of the file stayed behind."""
    import errno
    import os
    n, real = _card(app, VIDEO, ALEX), os.rmdir

    def rmdir(path, *a, **k):
        if "neo-send-" in str(path):
            raise OSError(errno.EIO, "disk fault")
        return real(path, *a, **k)
    with monkeypatch.context() as m:
        m.setattr(os, "rmdir", rmdir)
        first = _send(app, n, ALEX)
    _send(app, n, ALEX)
    assert len(out[VIDEO]) == 1, "uploaded twice"
    assert first.status_code == 200 and _meta(app.state.t_base, n, "c1")["sent"]


class Killed(BaseException):
    pass


def _killed(app, monkeypatch, n):  # noqa: F811
    from neo.web.routes import tasks
    base = app.state.t_base
    with monkeypatch.context() as m:
        _failing(m, Killed())
        with pytest.raises(Killed):
            tasks._send_task_draft(store=base, task=base.get_task(n), draft_id="c1", sender_email=ALEX)


def test_a_restart_in_the_middle_locks_it_and_the_thread_says_so(app, out, monkeypatch):  # noqa: F811
    from neo.web.routes import tasks
    base, n = app.state.t_base, _card(app, VIDEO, ALEX)
    _killed(app, monkeypatch, n)
    assert _send(app, n, ALEX).status_code == 409 and out[VIDEO] == []
    tasks.tell_interrupted_posts(app)
    assert "restarted" not in _said(base, n), "this process may still be at it"
    monkeypatch.setattr(tasks, "_THIS_RUN", "the next one")
    for _ in range(2):
        tasks.tell_interrupted_posts(app)
    assert _said(base, n).count("restarted") == 1 and "Look on YouTube first" in _said(base, n)
    assert _send(app, n, ALEX).status_code == 409 and out[VIDEO] == []


def test_a_turn_can_neither_write_nor_clear_it(app, out, monkeypatch):  # noqa: F811
    from neo.core import card_state
    from neo.web import card_seen
    from neo.web.routes import tasks
    base, n = app.state.t_base, _card(app, VIDEO, ALEX)
    before = card_seen.digest(base.get_task(n), base.get_vulcan_draft(n, "c1"), ALEX)
    _killed(app, monkeypatch, n)
    was = _meta(base, n, "c1")
    now = tasks._carry_card_meta(was, card_state.from_turn(
        {"type": "youtube", "title": "other", "video": "clip.mp4", "youtube_unknown": None}))
    assert now["youtube_unknown"] and json.dumps(now)
    assert card_seen.digest(base.get_task(n), base.get_vulcan_draft(n, "c1"), ALEX) == before
