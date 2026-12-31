"""Archiving or deleting a thread leaves its posts in the outside service's
queue, and they go out. The person is told how many, and where to stop them.
A card whose post is already gone there can be thrown away.

Invented people and posts; the social service is a stand-in."""
import json
import time

import pytest

from neo.domain import buffer
from neo.web import task_lifecycle
from neo.web.tests.test_grants_borrow import ALEX, _as, app  # noqa: F401 - app is a fixture
from neo.web.tests.test_shared_publishing_asks import SOCIAL, _card, out  # noqa: F401


def _at(seconds):
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(time.time() + seconds))


def _queued(app, posts=("p1", "p2"), due=3600, owner=ALEX, **more):  # noqa: F811
    return _card(app, SOCIAL, owner, buffer_scheduled=True, buffer_post_ids=list(posts),
                 buffer_due_at=_at(due) if isinstance(due, int) else due, **more)


@pytest.fixture(autouse=True)
def quick(monkeypatch):
    monkeypatch.setitem(task_lifecycle.stop_task_work.__kwdefaults__, "grace", 0)
    monkeypatch.setitem(task_lifecycle.purge_task.__kwdefaults__, "grace", 0)
    monkeypatch.setattr(task_lifecycle, "workspace_for", lambda store, task: None)


@pytest.mark.parametrize("how", ["archive", "delete", "purge"])
def test_the_person_is_told_and_the_posts_stay(app, out, how):  # noqa: F811
    n, c = _queued(app), _as(app, ALEX)
    r = c.delete(f"/api/tasks/{n}") if how == "delete" else c.post(f"/api/tasks/{n}/{how}")
    assert r.status_code == 200, r.text
    said = r.json()["purged" if how == "purge" else "stopped"]["still_queued"]
    assert said.startswith("2 posts") and "Buffer" in said
    assert ("card" in said) is (how != "purge")      # its card is gone then
    assert out["removed"] == []


@pytest.mark.parametrize("action", ["archive", "delete", "purge"])
def test_many_at_once_name_each_thread(app, out, action):  # noqa: F811
    one, none = _queued(app, ["p1"]), _card(app, SOCIAL, ALEX)
    r = _as(app, ALEX).post("/api/tasks/lifecycle",
                            json={"action": action, "task_numbers": [one, none]})
    assert sorted(r.json()["ok"]) == sorted([one, none]), r.text
    assert list(r.json()["still_queued"]) == [str(one)]
    assert r.json()["still_queued"][str(one)].startswith("1 post ")
    assert out["removed"] == []


@pytest.mark.parametrize("due,count", [(-3600, ""), (3600, "2 posts"), (None, "2 posts"), ("?", "2 posts")])
def test_what_has_gone_out_is_not_counted(app, out, due, count):  # noqa: F811
    base, n = app.state.t_base, _queued(app, due=due)
    said = task_lifecycle.stop_task_work(base, base.get_task(n)).get("still_queued", "")
    assert said.startswith(count) and bool(said) is bool(count)


def test_only_the_card_as_it_is_now_counts(app, out):  # noqa: F811
    base, n = app.state.t_base, _queued(app)
    base.append_vulcan_message(
        task_number=n, author="echo", source="web", body="Again.", now=int(time.time()) + 1,
        kind="draft", draft_id="c1",
        draft_meta_json=json.dumps({"type": "buffer", "body": "x", "draft_id": "c1"}))
    assert "still_queued" not in task_lifecycle.stop_task_work(base, base.get_task(n))


def test_a_refused_purge_leaves_the_words_about_running(app, out, monkeypatch):  # noqa: F811
    base, n = app.state.t_base, _queued(app)
    monkeypatch.setattr(task_lifecycle, "kill_task_processes",
                        lambda *a, **k: {"scan_failed": True, "left": []})
    with pytest.raises(task_lifecycle.StillRunning):
        task_lifecycle.purge_task(base, base.get_task(n))
    assert base.get_task(n)


# --- a post that is already gone there ----------------------------------------

GONE = [{"message": "Post not found", "extensions": {"code": "NOT_FOUND"}}]


def _service(monkeypatch, delete, read):
    """delete / read: the errors the service gives, or the data."""
    def graphql(self, query, variables=None):
        got = delete if "mutation" in query else read
        if isinstance(got, Exception):
            raise got
        if isinstance(got, list):
            buffer._raise_errors(query, got)
        return got
    monkeypatch.setattr(buffer.BufferClient, "graphql", graphql)


REFUSED = {"deletePost": {"__typename": "VoidMutationError", "message": "no"}}
HERE = {"post": {"__typename": "Post", "id": "p1", "status": "scheduled"}}


@pytest.fixture
def real_delete(app, monkeypatch):  # noqa: F811
    monkeypatch.setenv("ECHO_ALLOW_TEST_SEND", "1")     # graphql is a stand-in
    real = buffer.BufferClient.delete_post
    return lambda: monkeypatch.setattr(buffer.BufferClient, "delete_post", real)


@pytest.mark.parametrize("delete,read,free", [
    (GONE, HERE, True),
    (REFUSED, GONE, True),
    (REFUSED, HERE, False),
    (REFUSED, {"post": None}, False),
    (REFUSED, buffer.BufferError("HTTP 500: not found"), False),
    (buffer.BufferError("transport error"), buffer.BufferError("transport error"), False),
    ([*GONE, {"message": "x", "extensions": {"code": "UNEXPECTED"}}], HERE, False),
    ([{"message": "not found"}], HERE, False),
], ids=["gone", "gone on reading", "there", "empty answer", "down", "no network", "two errors", "no code"])
def test_only_a_plain_not_found_frees_the_card(real_delete, app, out, monkeypatch, delete, read, free):  # noqa: F811
    real_delete()
    _service(monkeypatch, delete, read)
    n = _queued(app, ["p1"])
    r = _as(app, ALEX).delete(f"/api/tasks/{n}/drafts/c1")
    assert (r.status_code == 200) is free, r.text
    if not free:
        kept = json.loads(app.state.t_base.get_vulcan_draft(n, "c1")["draft_meta_json"])
        assert kept["buffer_scheduled"] and kept["buffer_post_ids"] == ["p1"]
