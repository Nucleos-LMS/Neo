"""A card's Send publishes through the organization's shared account only for
somebody its sharing rule allows: the owner, or a member with the owner's yes.

Every path that reaches the one send function is here: the Send button, the
timer, a typed "yes, send it", a Slack tap. Before, a video card asked nobody
at all. The video and social services are stand-ins; nothing leaves the test.
"""
import json
import time
from pathlib import Path

import pytest

from neo.core import connections as conns
from neo.web.tests.test_grants_borrow import (  # noqa: F401 - app is a fixture
    ALEX, GUEST, KIT, ROBIN, _answer, _as, _ask, app)

VIDEO, SOCIAL = "google_youtube", "buffer"
CARDS = {
    VIDEO: {"type": "youtube", "title": "Invented video", "video": "clip.mp4",
            "description": "An invented description"},
    SOCIAL: {"type": "buffer", "body": "An invented post", "channels": ["linkedin"]},
}


@pytest.fixture
def out(app, monkeypatch, tmp_path):  # noqa: F811
    """What reached the outside world, by service."""
    from neo.domain import buffer, youtube
    from neo.web.routes import api, tasks
    creds = app.state.t_creds
    (creds / youtube.TOKEN_FILENAME).write_text(json.dumps({"access_token": "invented"}))
    (creds / youtube.FLAG_FILENAME).write_text("")
    (creds / "buffer_token.json").write_text(json.dumps({"api_key": "invented"}))
    monkeypatch.setattr(buffer, "TOKEN_FILE", creds / "buffer_token.json")
    seen = {VIDEO: [], SOCIAL: [], "removed": []}
    monkeypatch.setattr(youtube.YouTubeClient, "upload_video", lambda self, path, title, d="", **k: (
        seen[VIDEO].append(title), {"id": "v1", "url": "https://example.com/v1",
                                    "privacy_status": "public"})[1])
    monkeypatch.setattr(buffer.BufferClient, "publish", lambda self, text, **k: (
        seen[SOCIAL].append((text, k.get("scheduled_at"))), [{"id": "p1"}])[1])
    monkeypatch.setattr(buffer.BufferClient, "delete_post", lambda self, pid: seen["removed"].append(pid))
    monkeypatch.setattr(buffer.BufferClient, "get_posts", lambda self, ids: [])
    monkeypatch.setattr(buffer.BufferClient, "graphql",
                        lambda self, *a, **k: pytest.fail("a real call was tried"))
    ws = tmp_path / "ws"
    (ws / "attachments").mkdir(parents=True)
    (ws / "attachments" / "clip.mp4").write_bytes(b"x")
    monkeypatch.setattr(tasks, "_resolve_workspace", lambda task: ws)
    # The card's file is opened through api._attachment_file, which has its own name for it.
    monkeypatch.setattr(api, "_resolve_workspace", lambda task: ws)
    return seen


def _card(app, slug, owner=KIT, **more):  # noqa: F811
    base = app.state.t_base
    key = f"{slug}-{owner}-{time.monotonic_ns()}"
    n, _ = base.get_or_create_task(
        thread_ts=key, session_uuid=key, conversation_id=None, local_task_id=key,
        user_message="t", now=int(time.time()), task_kind="dm_claude", owner_email=owner)
    base.append_vulcan_message(
        task_number=n, author="echo", source="web", body="Ready to go.", now=int(time.time()),
        kind="draft", draft_id="c1",
        draft_meta_json=json.dumps({**CARDS[slug], "draft_id": "c1", **more}))
    return n


def _send(app, n, who):  # noqa: F811
    return _as(app, who).post(f"/api/tasks/{n}/drafts/c1/send", json={})


def _schedule(app, n, who, at=None):  # noqa: F811
    return _as(app, who).post(f"/api/tasks/{n}/drafts/c1/schedule",
                              json={"send_at": at or int(time.time()) + 3600})


def _look(app, n, who):  # noqa: F811
    """The card was on this person's screen, so only the sharing rule is left to refuse."""
    from neo.web import card_seen
    base = app.state.t_base
    card_seen._put_card((who, n, "c1"), base.get_vulcan_draft(n, "c1"), base.get_task(n))


def _yes(app, n, who=KIT):  # noqa: F811
    """What a tap on Schedule records."""
    from neo.web import card_seen
    base = app.state.t_base
    return card_seen.approval(base.get_task(n), base.get_vulcan_draft(n, "c1"), who)


def _refused(r):
    assert r.status_code == 403, (r.status_code, r.text)
    said = json.dumps(r.json())
    assert ALEX in said, f"it has to say who can approve: {said}"
    return said


@pytest.mark.parametrize("slug", [VIDEO, SOCIAL])
def test_a_member_without_a_yes_publishes_nothing(app, out, slug):  # noqa: F811
    _refused(_send(app, _card(app, slug), KIT))
    assert out[slug] == []


@pytest.mark.parametrize("slug", [VIDEO, SOCIAL])
def test_the_owner_and_an_approved_member_publish(app, out, slug):  # noqa: F811
    r = _send(app, _card(app, slug, ALEX), ALEX)
    assert r.status_code == 200 and len(out[slug]) == 1, r.text
    rid = _ask(app, slug=slug)
    _refused(_send(app, _card(app, slug), KIT))
    assert _answer(app, rid).status_code == 200
    r = _send(app, _card(app, slug), KIT)
    assert r.status_code == 200 and len(out[slug]) == 2, r.text
    _refused(_send(app, _card(app, slug, ROBIN), ROBIN))
    # Taken back, it stops at once.
    assert _as(app, ALEX).post(f"/api/connections/{slug}/take-back",
                               json={"email": KIT}).status_code == 200
    _refused(_send(app, _card(app, slug), KIT))
    assert len(out[slug]) == 2


@pytest.mark.parametrize("slug", [VIDEO, SOCIAL])
def test_a_guest_neither_sends_nor_schedules(app, out, slug):  # noqa: F811
    for how in (_send, _schedule):
        assert how(app, _card(app, slug, GUEST), GUEST).status_code == 403
    assert out[slug] == [] and app.state.t_base.list_due_scheduled_sends(
        now=int(time.time()) + 9999) == []


@pytest.mark.parametrize("slug", [VIDEO, SOCIAL])
def test_scheduling_is_refused_before_anything_is_queued(app, out, slug):  # noqa: F811
    _refused(_schedule(app, _card(app, slug), KIT))
    assert out[slug] == [] and app.state.t_base.list_due_scheduled_sends(
        now=int(time.time()) + 9999) == []


def test_the_timer_asks_again_and_says_so_once(app, out):  # noqa: F811
    """Yes when it was scheduled, taken back before it fired."""
    from neo.web.routes import tasks
    base = app.state.t_base
    n = _card(app, VIDEO)
    base.schedule_draft_send(
        n, "c1", int(time.time()) - 5, created_by=KIT, approved=_yes(app, n))
    assert tasks.poll_scheduled_sends(app) == 0
    assert out[VIDEO] == []
    assert base.list_due_scheduled_sends() == [], "it would be tried again for ever"
    assert ALEX in json.dumps([dict(m) for m in base.list_vulcan_messages(n)], default=str)


def test_the_timer_still_fires_for_an_approved_member(app, out):  # noqa: F811
    from neo.web.routes import tasks
    assert _answer(app, _ask(app, slug=VIDEO)).status_code == 200
    n = _card(app, VIDEO)
    app.state.t_base.schedule_draft_send(
        n, "c1", int(time.time()) - 5, created_by=KIT, approved=_yes(app, n))
    assert tasks.poll_scheduled_sends(app) == 1 and len(out[VIDEO]) == 1


@pytest.mark.parametrize("slug", [VIDEO, SOCIAL])
def test_typed_or_tapped_in_slack_is_the_same_question(app, out, slug):  # noqa: F811
    from neo.web.routes import tasks
    base = app.state.t_base
    n = _card(app, slug)
    got = tasks._send_task_draft(store=base, task=dict(base.get_task(n)), draft_id="c1",
                                 sender_email=KIT)
    assert got["status"] == 403 and ALEX in got["detail"] and out[slug] == []


def test_a_queued_post_is_cancelled_only_by_somebody_allowed(app, out):  # noqa: F811
    n = _card(app, SOCIAL, buffer_scheduled=True, buffer_post_ids=["p1"])
    url = f"/api/tasks/{n}/drafts/c1/schedule"
    _refused(_as(app, KIT).delete(url))
    _refused(_schedule(app, n, KIT))
    assert out["removed"] == [] and out[SOCIAL] == []
    assert _answer(app, _ask(app, slug=SOCIAL)).status_code == 200
    assert _as(app, KIT).delete(url).status_code == 200
    assert out["removed"] == ["p1"]


def test_a_refused_post_does_not_make_its_picture_public(app, out, monkeypatch):  # noqa: F811
    from neo.web.routes import tasks
    made = []
    monkeypatch.setattr(tasks, "_publish_attachment_for_fetcher",
                        lambda *a, **k: made.append(a) or "https://example.com/p.png")
    n = _card(app, SOCIAL, image="/api/tasks/1/attachments/p.png")
    _refused(_send(app, n, KIT))
    assert made == []


def test_a_rule_that_cannot_be_read_is_a_no(app, out, monkeypatch):  # noqa: F811
    monkeypatch.setattr(conns, "shared_session_denial",
                        lambda *a, **k: (_ for _ in ()).throw(OSError("invented")))
    monkeypatch.setattr(conns, "credentials_for",
                        lambda *a, **k: (_ for _ in ()).throw(OSError("invented")))
    r = _send(app, _card(app, VIDEO), KIT)
    assert r.status_code == 403 and out[VIDEO] == []


@pytest.mark.parametrize("slug", [VIDEO, SOCIAL])
def test_the_card_offers_send_only_to_who_may(app, out, slug):  # noqa: F811
    from neo.web.routes import tasks
    base, meta = app.state.t_base, {**CARDS[slug], "draft_id": "c1"}

    def may(who):
        return tasks._draft_viewer_block(meta, who, KIT, base)
    assert may(ALEX)["can_send"] is True
    assert may(KIT)["can_send"] is False and ALEX in may(KIT)["reason"]
    assert _answer(app, _ask(app, slug=slug)).status_code == 200
    assert may(KIT)["can_send"] is True


def test_throwing_a_queued_card_away_takes_the_post_out(app, out):  # noqa: F811
    """The card used to vanish while the post still went out at its time."""
    base = app.state.t_base
    n = _card(app, SOCIAL, buffer_scheduled=True, buffer_post_ids=["p1"])
    url = f"/api/tasks/{n}/drafts/c1"
    _refused(_as(app, KIT).delete(url))
    assert out["removed"] == [] and base.get_vulcan_draft(n, "c1")
    assert _answer(app, _ask(app, slug=SOCIAL)).status_code == 200
    r = _as(app, KIT).delete(url)
    assert r.status_code == 200 and out["removed"] == ["p1"], r.text


def test_a_text_leaves_only_as_the_phones_owner(app, monkeypatch):  # noqa: F811
    """One outbox, drained by one person's Mac."""
    from neo.domain import imessages
    monkeypatch.setenv("ECHO_ALLOW_TEST_SEND", "1")     # it ends in a local queue
    CARDS["imessage"] = {"type": "imessage", "handle": "+14155550100", "body": "Invented"}
    try:
        _refused(_send(app, _card(app, "imessage"), KIT))
        assert imessages.pending_outbound() == []
        r = _send(app, _card(app, "imessage", ALEX), ALEX)
        assert r.status_code == 200 and len(imessages.pending_outbound()) == 1, r.text
    finally:
        del CARDS["imessage"]


def test_the_older_send_address_asks_the_same(app, out):  # noqa: F811
    for who in (KIT, GUEST):
        n = _card(app, VIDEO, who)
        _look(app, n, who)
        assert _as(app, who).post(f"/tasks/{n}/draft/c1/send").status_code == 403
    mail = _card(app, VIDEO, GUEST, type="email", to=["a@example.com"], body="Invented")
    _look(app, mail, GUEST)
    assert _as(app, GUEST).post(f"/tasks/{mail}/draft/c1/send").status_code == 403
    assert out[VIDEO] == []


@pytest.mark.parametrize("module,config", [
    ("youtube", "YouTubeConfig"), ("app_plugins.google_admin.client", "GoogleAdminConfig"),
    ("app_plugins.facebook_marketplace.client", "FacebookMarketplaceConfig"),
    ("hotels_browser", "HotelsBrowserConfig"), ("booking_browser", "BookingBrowserConfig"),
    ("buffer", "BufferConfig")])
def test_a_shared_sign_in_is_never_opened_for_nobody(app, monkeypatch, module, config):  # noqa: F811
    """Inside or outside a turn: a blank name is not the organization."""
    import importlib
    load = getattr(importlib.import_module(f"neo.domain.{module}"), config).load
    for who in ("", "unverified:someone"):
        with pytest.raises(Exception) as e:
            load(who)
        assert "saying who" in str(e.value) or "who it is for" in str(e.value) \
            or "could not" in str(e.value).lower() \
            or "identity unresolved" in str(e.value), str(e.value)


@pytest.mark.parametrize("who,card,sent", [
    (GUEST, "", False), (KIT, "", True), (ALEX, KIT, False), (KIT, KIT, True)])
def test_typing_yes_is_no_way_around_the_button(app, out, monkeypatch, who, card, sent):  # noqa: F811
    """A guest, or somebody the card was not made for, is refused at the button."""
    from neo.core import approval_resolver
    from neo.web.routes import tasks
    base = app.state.t_base
    monkeypatch.setattr(approval_resolver, "resolve", lambda body, cards, **k: cards[0]["draft_id"])
    if who == GUEST:          # leave only the question about guests
        monkeypatch.setattr(tasks, "_shared_send_denial", lambda dtype, person: "",
                            raising=False)
    else:
        assert _answer(app, _ask(app, slug=VIDEO)).status_code == 200
    n = _card(app, VIDEO)
    if card:
        base.append_vulcan_message(
            task_number=n, author="echo", source="web", body="Yours.", now=int(time.time()),
            kind="draft", draft_id="c1", audience=card,
            draft_meta_json=json.dumps({**CARDS[VIDEO], "draft_id": "c1"}))
    _look(app, n, who)
    tasks.try_freetext_approval(store=base, task=dict(base.get_task(n)),
                                body="yes, send it", author=who)
    assert bool(out[VIDEO]) is sent
    if who == GUEST:
        assert "come from a member" in base.list_vulcan_messages(n)[-1]["body"]


def test_a_guests_refused_send_saves_nothing(app, out):  # noqa: F811
    n = _card(app, SOCIAL, GUEST)
    r = _as(app, GUEST).post(f"/api/tasks/{n}/drafts/c1/send", json={"body": "Changed words"})
    assert r.status_code == 403
    assert "Changed words" not in json.dumps(
        [dict(m) for m in app.state.t_base.list_vulcan_messages(n)], default=str)


def test_a_members_refused_send_saves_nothing(app, out):  # noqa: F811
    n = _card(app, SOCIAL)
    _refused(_as(app, KIT).post(f"/api/tasks/{n}/drafts/c1/send",
                                json={"snapshot": {"body": "Changed words"}}))
    assert "Changed words" not in json.dumps(
        [dict(m) for m in app.state.t_base.list_vulcan_messages(n)], default=str)


@pytest.mark.parametrize("allowed", [False, True])
def test_a_typed_yes_in_slack_only_brings_the_card_back(app, out, monkeypatch, allowed):  # noqa: F811
    """A program can type in Slack too: the words send nothing, for anybody,
    and nobody hears "Sent". The card's button is what asks the rule."""
    from neo.channels.slack import bot
    from neo.core import approval_resolver
    from neo.web.routes import tasks
    base = app.state.t_base
    monkeypatch.setattr(approval_resolver, "resolve", lambda body, cards, **k: cards[0]["draft_id"])
    if allowed:
        assert _answer(app, _ask(app, slug=SOCIAL)).status_code == 200
    n = _card(app, SOCIAL)
    card = tasks.freetext_card(store=base, task=dict(base.get_task(n)),
                               body="yes, send it", armed_by=KIT)
    assert card and card["draft_id"] == "c1"
    said = []
    monkeypatch.setattr(bot, "_post_internal",
                        lambda path, payload, **k: {"ok": False, "needs_button": True, **card})
    monkeypatch.setattr(bot, "store", base)
    assert bot._try_freetext_approval(n, "U1", "yes, send it",
                                      reply=lambda **k: said.append(k["text"])) is True
    assert out[SOCIAL] == [] and said == [bot.TYPED_YES_NOTE]
    assert "Sent." not in said[0]
    # The button, as KIT: sent with the owner's yes, refused by name without it.
    got = tasks._send_task_draft(store=base, task=dict(base.get_task(n)), draft_id="c1",
                                 sender_email=KIT)
    assert len(out[SOCIAL]) == int(allowed), got
    assert allowed or (got["status"] == 403 and ALEX in got["detail"])
