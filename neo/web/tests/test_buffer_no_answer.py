"""Buffer was asked to post and no answer came: it may be out. Never ask twice."""
from __future__ import annotations

import http.client
import io
import json
import socket
import time
import urllib.error
import urllib.request

import pytest

from neo.domain import buffer
from neo.web.tests.test_grants_borrow import ALEX, _as, app  # noqa: F401 - app is a fixture
from neo.web.tests.test_only_what_was_approved import QUEUED, _meta, _said
from neo.web.tests.test_shared_publishing_asks import (  # noqa: F401 - out is a fixture
    SOCIAL, _card, _schedule, _send, out)

ASK, READ = "mutation($i: X!) { createPost { id } }", "query { account { id } }"


def _http(code):
    return urllib.error.HTTPError("https://x.example", code, "", {}, io.BytesIO(b"said"))


@pytest.mark.parametrize("fault,unknown", [
    (TimeoutError("read timed out"), True),
    (ConnectionResetError(), True),
    (http.client.RemoteDisconnected(), True),
    (http.client.IncompleteRead(b""), True),
    (urllib.error.URLError(TimeoutError()), True),
    (urllib.error.URLError(BrokenPipeError()), True),
    (_http(502), True),
    (_http(408), True),
    (b"<html>", True),
    (_http(400), False),
    (_http(401), False),
    (_http(429), False),
    (urllib.error.URLError(ConnectionRefusedError()), False),
    (urllib.error.URLError(socket.gaierror()), False),
    (b'{"errors": [{"message": "no", "extensions": {"code": "FORBIDDEN"}}]}', False),
    # Buffer: repeat a write only when the error shows that it never happened.
    (b'{"errors": [{"message": "no", "extensions": {"code": "UNEXPECTED"}}]}', True),
    (b'{"errors": [{"message": "no"}]}', True),
    (b'[]', True),
    (b'{"data": null}', True),
])
def test_what_counts_as_no_answer(monkeypatch, fault, unknown):
    def urlopen(*a, **k):
        if isinstance(fault, Exception):
            raise fault
        return io.BytesIO(fault)
    monkeypatch.setattr(urllib.request, "urlopen", urlopen)
    c = buffer.BufferClient(buffer.BufferConfig(api_key="invented"))
    with pytest.raises(buffer.BufferError) as e:
        c.graphql(ASK)
    assert isinstance(e.value, buffer.BufferUnsure) is unknown
    if not isinstance(fault, urllib.error.HTTPError):       # its text can be read once
        with pytest.raises(buffer.BufferError) as e:
            c.graphql(READ)
        assert not isinstance(e.value, buffer.BufferUnsure)


@pytest.fixture
def silent(app, out, monkeypatch):  # noqa: F811
    """Buffer answers for ``made`` channels and is silent on the next."""
    asked, made = [], []

    def publish(self, text, **k):
        asked.append(k.get("scheduled_at"))
        if made:
            raise buffer.BufferPartial("timed out", [{"id": i} for i in made],
                                       [f"ch-{i}" for i in made], ["x"], unsure=True)
        raise buffer.BufferUnsure("no answer from Buffer: timed out")
    monkeypatch.setattr(buffer.BufferClient, "publish", publish)
    return asked, made


@pytest.mark.parametrize("first", [_send, _schedule])
def test_it_is_asked_once_and_the_person_is_told(app, silent, first):  # noqa: F811
    asked, _made = silent
    base, n = app.state.t_base, _card(app, SOCIAL, ALEX)
    r = first(app, n, ALEX)
    assert r.status_code == 409 and "Look in Buffer first" in r.json()["detail"], r.text
    assert _said(base, n).count("Look in Buffer first") == 1
    assert not _meta(base, n, "c1").get("sent")
    for again in (_send, _schedule):
        r = again(app, n, ALEX)
        assert r.status_code == 409 and r.json()["error"] == "outcome_unknown", r.text
    assert len(asked) == 1


def test_the_timer_gives_up_on_it(app, silent):  # noqa: F811
    from neo.web.routes import tasks
    from neo.web.tests.test_shared_publishing_asks import _yes
    asked, _made = silent
    base, n = app.state.t_base, _card(app, SOCIAL, ALEX)
    base.schedule_draft_send(n, "c1", int(time.time()) - 5, created_by=ALEX, approved=_yes(app, n, ALEX))
    for _ in range(3):
        assert tasks.poll_scheduled_sends(app) == 0
    assert len(asked) == 1 and base.get_scheduled_draft_send(n, "c1")["status"] == "canceled"


def test_the_channels_that_did_answer_are_named(app, silent):  # noqa: F811
    _asked, made = silent
    made.append("p7")
    base, n = app.state.t_base, _card(app, SOCIAL, ALEX)
    r = _send(app, n, ALEX)
    assert (r.status_code, r.json()["error"]) == (409, "outcome_unknown")
    assert "some channels, but not for X" in r.json()["detail"]
    assert _meta(base, n, "c1")["buffer_part"]["posts"] == ["p7"]


def test_a_move_without_an_answer_took_the_old_post_off_first(app, out, silent):  # noqa: F811
    """Or both could go out: the old one at its time and the new one at its own."""
    base = app.state.t_base
    n = _card(app, SOCIAL, ALEX, buffer_due_at="2999-01-01T00:00:00Z", **QUEUED)
    r = _schedule(app, n, ALEX)
    assert r.status_code == 409 and "planned before is off Buffer" in r.json()["detail"], r.text
    assert out["removed"] == ["p1"] and "buffer_post_ids" not in _meta(base, n, "c1")
    for _ in range(2):      # nothing here can take back the one Buffer never answered for
        r = _as(app, ALEX).delete(f"/api/tasks/{n}/drafts/c1/schedule")
        assert r.status_code == 409 and "Look in Buffer" in r.json()["detail"], r.text
    assert out["removed"] == ["p1"]


def test_channels_planned_beside_one_without_an_answer_come_off(app, out, silent):  # noqa: F811
    _asked, made = silent
    made.append("p7")
    base, n = app.state.t_base, _card(app, SOCIAL, ALEX)
    assert "Cancel the schedule" in _schedule(app, n, ALEX).json()["detail"]
    r = _as(app, ALEX).delete(f"/api/tasks/{n}/drafts/c1/schedule")
    assert r.status_code == 409 and out["removed"] == ["p7"], r.text
    assert "buffer_part_planned" not in _meta(base, n, "c1")


def test_a_restart_while_buffer_is_asked_counts_as_no_answer(app, out, monkeypatch):  # noqa: F811
    class Killed(BaseException):
        pass

    def publish(self, text, **k):
        raise Killed()
    n = _card(app, SOCIAL, ALEX)
    base = app.state.t_base
    from neo.web.routes import tasks
    with monkeypatch.context() as m:
        m.setattr(buffer.BufferClient, "publish", publish)
        with pytest.raises(Killed):
            tasks._send_task_draft(store=base, task=base.get_task(n), draft_id="c1", sender_email=ALEX)
    assert _send(app, n, ALEX).status_code == 409 and out[SOCIAL] == []


def test_a_plain_refusal_can_be_tried_again(app, out, monkeypatch):  # noqa: F811
    def publish(self, text, **k):
        raise buffer.BufferError("HTTP 401: no")
    n = _card(app, SOCIAL, ALEX)
    with monkeypatch.context() as m:
        m.setattr(buffer.BufferClient, "publish", publish)
        assert _send(app, n, ALEX).status_code == 502
    assert _send(app, n, ALEX).status_code == 200 and len(out[SOCIAL]) == 1
    m = _meta(app.state.t_base, n, "c1")
    assert m["sent"] and "buffer_unknown" not in m


def test_a_turn_can_neither_write_nor_clear_it():
    from neo.core import card_state
    from neo.web.routes import tasks
    assert card_state.from_turn({"body": "x", "buffer_unknown": None}) == {"body": "x"}
    was = {"type": "buffer", "body": "x", "buffer_unknown": {"at": 1}}
    now = tasks._carry_card_meta(was, card_state.from_turn({"type": "buffer", "body": "y", "buffer_unknown": None}))
    assert now["buffer_unknown"] == {"at": 1} and json.dumps(now)


# --- one post per channel: what Buffer's answer for one of them means --------

def _answers(monkeypatch, *answers):
    """The client with two channels; ``answers`` are what createPost says."""
    asked, left = [], list(answers)

    def graphql(self, query, variables=None):
        assert "createPost" in query
        asked.append(variables["input"]["channelId"])
        a = left.pop(0)
        if isinstance(a, Exception):
            raise a
        return {"createPost": a}
    monkeypatch.setattr(buffer, "assert_can_send", lambda what: None)
    monkeypatch.setattr(buffer.BufferClient, "graphql", graphql)
    monkeypatch.setattr(buffer.BufferClient, "list_channels", lambda self, **k: [
        {"id": "A", "service": "linkedin"}, {"id": "B", "service": "twitter"}])
    return asked, buffer.BufferClient(buffer.BufferConfig(api_key="invented"))


def _took(pid):
    return {"__typename": "PostActionSuccess", "post": {"id": pid}}


@pytest.mark.parametrize("answer,unsure", [
    ({"__typename": "UnexpectedError", "message": "m"}, True),
    ({"__typename": "RestProxyError", "message": "m"}, True),
    ({"__typename": "SomethingNew"}, True),
    (None, True),
    ({"__typename": "PostActionSuccess", "post": {}}, True),
    ({"__typename": "InvalidInputError", "message": "m"}, False),
    ({"__typename": "LimitReachedError", "message": "m"}, False),
    ({"__typename": "UnauthorizedError", "message": "m"}, False),
    ({"__typename": "NotFoundError", "message": "m"}, False),
])
def test_only_a_clear_no_is_a_no(monkeypatch, answer, unsure):
    _asked, c = _answers(monkeypatch, answer)
    with pytest.raises(buffer.BufferError) as e:
        c.publish("x", services=["linkedin"])
    assert isinstance(e.value, buffer.BufferUnsure) is unsure
    _asked, c = _answers(monkeypatch, _took("p1"), answer)
    with pytest.raises(buffer.BufferPartial) as e:
        c.publish("x", services=["linkedin", "x"])
    assert (e.value.unsure, e.value.channel_ids, e.value.left) == (unsure, ["A"], ["twitter"])


@pytest.mark.parametrize("view,unsure", [
    ({"id": "h1", "status": "pending"}, True), ({"id": "h1", "status": "unknown"}, True),
    ({"status": "unknown"}, True), (503, True), (None, True),
    ({"id": "h1", "status": "denied"}, False), ({"id": "h1", "status": "expired"}, False),
    ({"error": "not_found"}, False), (422, False)])
def test_a_running_task_does_not_call_it_failed(monkeypatch, view, unsure):
    from neo.core import turn_api, turn_send
    c = buffer.BufferClient(buffer.BufferConfig(api_key=""))

    def fetch(*a, **k):
        if isinstance(view, int):
            raise urllib.error.HTTPError("/", view, "x", None, None)
        if view is None:
            return None
        raise turn_send.NotSentYet(view)
    monkeypatch.setattr(turn_api, "in_turn", lambda: True)
    monkeypatch.setattr(turn_api, "fetch", fetch)
    with pytest.raises(buffer.BufferError) as e:
        c.graphql(ASK)
    assert isinstance(e.value, buffer.BufferUnsure) is unsure


@pytest.fixture
def two(app, out, monkeypatch):  # noqa: F811
    """LinkedIn takes a post; X does what ``says`` holds, then takes it too."""
    says, reached = [], []

    def publish(self, text, services=None, skip_channel_ids=(), **k):
        posts, chans = [], []
        for s in services:
            if f"ch-{s}" in skip_channel_ids:
                continue
            if s == "x" and says:
                raise buffer.BufferPartial(says.pop(0), posts, chans, ["x"])
            reached.append((s, k.get("scheduled_at")))
            posts.append({"id": f"p-{s}-{len(reached)}"})
            chans.append(f"ch-{s}")
        return posts
    monkeypatch.setattr(buffer.BufferClient, "publish", publish)
    return says, reached


def test_the_next_press_reaches_only_the_channels_without_it(app, two):  # noqa: F811
    says, reached = two
    says.append("too long")
    base, n = app.state.t_base, _card(app, SOCIAL, ALEX, channels=["linkedin", "x"])
    r = _send(app, n, ALEX)
    assert r.status_code == 502 and r.json()["error"] == "partly_sent", r.text
    assert "only where it is missing" in _said(base, n)
    assert _send(app, n, ALEX).status_code == 200
    assert [s for s, _ in reached] == ["linkedin", "x"]
    m = _meta(base, n, "c1")
    assert m["sent"] and m["buffer_post_ids"] == ["p-linkedin-1", "p-x-2"] and "buffer_part" not in m


def test_the_rest_can_be_scheduled_and_a_cancel_leaves_what_is_live(app, out, two):  # noqa: F811
    says, reached = two
    says.append("too long")
    base, n = app.state.t_base, _card(app, SOCIAL, ALEX, channels=["linkedin", "x"])
    _send(app, n, ALEX)
    assert _schedule(app, n, ALEX).status_code == 200
    assert [s for s, _ in reached] == ["linkedin", "x"]
    assert _as(app, ALEX).delete(f"/api/tasks/{n}/drafts/c1/schedule").status_code == 200
    assert out["removed"] == ["p-x-2"]
    assert _send(app, n, ALEX).status_code == 200
    assert [s for s, _ in reached] == ["linkedin", "x", "x"]


def test_a_card_whose_channels_all_have_it_is_not_scheduled(app, two):  # noqa: F811
    says, reached = two
    says.append("too long")
    base, n = app.state.t_base, _card(app, SOCIAL, ALEX, channels=["linkedin", "x"])
    _send(app, n, ALEX)
    m = _meta(base, n, "c1")
    base.update_vulcan_draft(n, "c1", draft_meta_json=json.dumps({**m, "channels": ["linkedin"]}))
    r = _schedule(app, n, ALEX)
    assert r.status_code == 409 and "already" in r.json()["detail"] and len(reached) == 1
    assert "buffer_unknown" not in _meta(base, n, "c1")


def test_a_turn_cannot_say_which_channels_have_it():
    from neo.core import card_state
    assert card_state.from_turn({"body": "x", "buffer_part": {"channels": ["A"]}}) == {"body": "x"}


def test_after_a_restart_the_thread_says_so_once(app, out, monkeypatch):  # noqa: F811
    from neo.web.routes import tasks

    class Killed(BaseException):
        pass

    def publish(self, text, **k):
        raise Killed()
    base, n = app.state.t_base, _card(app, SOCIAL, ALEX)
    with monkeypatch.context() as m:
        m.setattr(buffer.BufferClient, "publish", publish)
        with pytest.raises(Killed):
            tasks._send_task_draft(store=base, task=base.get_task(n), draft_id="c1", sender_email=ALEX)
    monkeypatch.setattr(tasks, "_THIS_RUN", "the next one")
    for _ in range(2):
        tasks.tell_interrupted_posts(app)
    assert _said(base, n).count("restarted") == 1 and "Look in Buffer first" in _said(base, n)


def test_a_no_answer_that_was_told_is_not_told_again_after_a_restart(app, silent, monkeypatch):  # noqa: F811
    from neo.web.routes import tasks
    base, n = app.state.t_base, _card(app, SOCIAL, ALEX)
    _send(app, n, ALEX)
    monkeypatch.setattr(tasks, "_THIS_RUN", "the next one")
    tasks.tell_interrupted_posts(app)
    assert "restarted" not in _said(base, n)


def test_a_task_that_posts_to_some_channels_notes_which(app, monkeypatch):  # noqa: F811
    from neo.core import storage
    base, n = app.state.t_base, _card(app, SOCIAL, ALEX)
    monkeypatch.setattr(storage, "current_task_number", lambda: n)
    monkeypatch.setattr(storage, "open_default_store", lambda: base)

    def publish(self, text, **k):
        raise buffer.BufferPartial("no", [{"id": "p1"}], ["A"], ["x"])
    monkeypatch.setattr(buffer.BufferClient, "publish", publish)
    monkeypatch.setattr(buffer.BufferClient, "__init__", lambda self, *a, **k: None)
    with pytest.raises(buffer.BufferPartial):
        buffer.publish("An invented post", user=ALEX, services=["linkedin", "x"])
    m = _meta(base, n, "c1")
    assert m["buffer_part"] == {"channels": ["A"], "posts": ["p1"]} and not m.get("sent")
