"""A thread file saved again under the same name between the look and the tap.

The card holds only the file's name. What was looked at goes to the browser
with the card, and into the button of the card in Slack.
"""
from __future__ import annotations

import json
import os
from pathlib import Path

import pytest

from neo.web import card_seen
from neo.web.tests.test_grants_borrow import ALEX, _as, app  # noqa: F401 - app is a fixture
from neo.web.tests.test_only_what_was_approved import _meta, _rewrite
from neo.web.tests.test_shared_publishing_asks import SOCIAL, VIDEO, _card, out  # noqa: F401
from neo.web.tests.test_slack_card_action_route import (  # noqa: F401 - a fixture
    _call, _identity, _service_secret)


@pytest.fixture
def pic(app, out, tmp_path):  # noqa: F811
    f = tmp_path / "ws" / "attachments" / "pic one.png"
    f.write_bytes(b"first")
    n = _card(app, SOCIAL, ALEX)
    _rewrite(app.state.t_base, n, "c1", image=f"/api/tasks/{n}/attachments/pic%20one.png")
    return n, f


def _swap(f: Path) -> None:
    """Same name, size and written time; only the disk's own clock tells."""
    was = f.stat()
    new = f.with_name("other.tmp")
    new.write_bytes(b"other"[:was.st_size].ljust(was.st_size, b"x"))
    os.utime(new, ns=(was.st_atime_ns, was.st_mtime_ns))
    new.replace(f)


def _served(app, n) -> dict:  # noqa: F811
    r = _as(app, ALEX).get(f"/api/tasks/{n}/messages")
    assert r.status_code == 200, r.text
    rows = r.json()["messages"]
    return next(m["draft_meta"] for m in rows if m.get("draft_id") == "c1")


def _tap(app, n, shown, how="send", **snapshot):  # noqa: F811
    body = {"shown": shown, "snapshot": snapshot}
    if how == "schedule":
        import time
        body["send_at"] = int(time.time()) + 3600
    return _as(app, ALEX).post(f"/api/tasks/{n}/drafts/c1/{how}", json=body)


@pytest.mark.parametrize("how", ["send", "schedule"])
def test_a_swapped_picture_does_not_go(app, out, pic, how):  # noqa: F811
    n, f = pic
    shown = _served(app, n)
    assert list(shown[card_seen.FILES]) == ["pic one.png"]
    _swap(f)
    r = _tap(app, n, shown, how)
    assert r.status_code == 409 and r.json()["error"] == "card_changed", r.text
    assert out[SOCIAL] == []
    again = _served(app, n)
    assert again[card_seen.FILES] != shown[card_seen.FILES]
    assert _tap(app, n, again, how).status_code == 200 and len(out[SOCIAL]) == 1


def test_an_untouched_picture_goes(app, out, pic):  # noqa: F811
    n, _f = pic
    assert _tap(app, n, _served(app, n), body="My own words").status_code == 200
    assert len(out[SOCIAL]) == 1


def test_a_swapped_video_does_not_go(app, out, tmp_path):  # noqa: F811
    n = _card(app, VIDEO, ALEX)
    shown = _served(app, n)
    assert shown[card_seen.FILES]
    _swap(tmp_path / "ws" / "attachments" / "clip.mp4")
    assert _tap(app, n, shown).status_code == 409 and out[VIDEO] == []


def test_a_file_that_was_not_there_yet_does_not_go(app, out, pic):  # noqa: F811
    n, f = pic
    f.unlink()
    shown = _served(app, n)
    assert card_seen.FILES not in shown
    f.write_bytes(b"late")
    assert _tap(app, n, shown).status_code == 409 and out[SOCIAL] == []


def test_a_file_name_the_person_typed_is_their_own_words(app, out, pic):  # noqa: F811
    n, f = pic
    f.with_name("notes.txt").write_text("x")
    assert _tap(app, n, _served(app, n), body="As in notes.txt").status_code == 200
    assert len(out[SOCIAL]) == 1


def test_a_turn_cannot_write_the_mark(app, out, pic):  # noqa: F811
    n, f = pic
    right = _served(app, n)[card_seen.FILES]
    _rewrite(app.state.t_base, n, "c1", **{card_seen.FILES: {"pic one.png": "planted"}})
    assert _served(app, n)[card_seen.FILES] == right
    f.unlink()
    assert card_seen.FILES not in _served(app, n)


def test_a_tab_that_sends_nothing_back_is_held_to_what_it_was_served(app, out, pic):  # noqa: F811
    n, f = pic
    _served(app, n)
    _swap(f)
    r = _as(app, ALEX).post(f"/api/tasks/{n}/drafts/c1/send", json={})
    assert r.status_code == 409 and out[SOCIAL] == [], r.text


# --- the card in Slack ----------------------------------------------------------------

@pytest.fixture
def slack(app, pic, monkeypatch):  # noqa: F811
    """The card as posted in the task's Slack thread; ``tap()`` answers with the mark of
    its newest message. (A post for social media has no button there, so a tap on one is
    a press nobody was offered: it is held to the same mark.)"""
    from neo.core import identity
    from neo.domain.app_plugins.slack import transmit
    from neo.web.routes import tasks
    base, (n, f), posted, marks = app.state.t_base, pic, [], []
    drawn = tasks._as_drawn_in_chat
    monkeypatch.setattr(tasks, "connected_channels", lambda *a, **k: [
        {"kind": "slack", "address": {"channel": "C1", "thread_ts": "1.0"}}])
    monkeypatch.setattr(tasks, "_as_drawn_in_chat",
                        lambda *a, **k: (got := drawn(*a, **k), marks.append(got[1]))[0])
    monkeypatch.setattr(transmit, "post", lambda **kw: posted.append(kw) or {"ok": True})
    monkeypatch.setattr(identity, "resolve_identity", lambda **kw: ALEX)

    def tap(**shown):
        return _call(app, {"task_number": n, "draft_id": "c1", "slack_user_id": "U1",
                           **(shown or {"shown": marks[-1]})})
    assert tasks.post_cards_to_slack(base, base.get_task(n), [("draft", _meta(base, n, "c1"))]) == 1
    return n, f, posted, tap


def test_a_tap_on_the_card_as_posted_goes(app, out, slack):  # noqa: F811
    _n, _f, _posted, tap = slack
    assert tap()[0] == 200 and len(out[SOCIAL]) == 1


@pytest.mark.parametrize("what", ["text", "file"])
def test_a_card_changed_after_it_was_posted_is_shown_again(app, out, slack, what):  # noqa: F811
    n, f, posted, tap = slack
    if what == "text":
        _rewrite(app.state.t_base, n, "c1", body="Other words")
    else:
        _swap(f)
    status, said = tap()
    assert status == 409 and said["error"] == "card_changed" and out[SOCIAL] == []
    assert len(posted) == 2
    assert what == "file" or "Other words" in json.dumps(posted[1]["blocks"])
    assert tap()[0] == 200 and len(out[SOCIAL]) == 1


def test_a_change_seen_in_the_app_does_not_make_the_old_message_good(app, out, slack):  # noqa: F811
    n, _f, posted, tap = slack
    _rewrite(app.state.t_base, n, "c1", body="Other words")
    _served(app, n)
    assert tap()[0] == 409 and len(posted) == 2 and out[SOCIAL] == []


@pytest.mark.parametrize("swapped", [False, True])
def test_a_button_from_before_the_mark_shows_the_card_again(app, out, slack, swapped):  # noqa: F811
    n, f, posted, tap = slack
    _served(app, n)
    if swapped:
        _swap(f)
    assert tap(shown="")[0] == 409 and out[SOCIAL] == [] and len(posted) == 2


def test_a_tap_on_a_card_that_went_says_so(app, out, slack):  # noqa: F811
    _n, _f, posted, tap = slack
    assert tap()[0] == 200
    status, said = tap(shown="")
    assert status == 200 and said["already_sent"] and len(posted) == 1 and len(out[SOCIAL]) == 1


def test_the_slack_side_passes_the_mark_on(monkeypatch):
    monkeypatch.setenv("SLACK_BOT_TOKEN", "xoxb-test")
    monkeypatch.setenv("SLACK_APP_TOKEN", "xapp-test")
    from neo.channels.slack import bot
    from neo.core.card_view import action_value
    asked = []
    monkeypatch.setattr(bot, "_is_allowed", lambda uid, client=None: True)
    monkeypatch.setattr(bot, "_post_internal", lambda path, body, **k: asked.append(body) or {"ok": True})
    bot._dispatch_card_action({"user": {"id": "U1"}, "actions": [{"value": action_value(4, "c1", "abc")}]}, None)
    assert asked == [{"task_number": 4, "draft_id": "c1", "slack_user_id": "U1", "shown": "abc"}]


def test_another_pasted_key_is_another_account(tmp_path, monkeypatch):
    """Buffer's file names no account; a new key may open somebody else's."""
    from neo.core import connections
    from neo.web import card_seen
    f = tmp_path / "buffer_token.json"
    monkeypatch.setattr(connections, "token_path", lambda who, slug: f)

    def mark(**file):
        f.write_text(json.dumps(file))
        return card_seen._goes_out_from({"type": "buffer"}, "alex@example.com")
    first = mark(api_key="invented-1")
    assert mark(api_key="invented-1", checked_at=2) == first != mark(api_key="invented-2")
    assert "invented" not in str(first)
    assert mark(access_token="a") == mark(access_token="b")      # renews itself
