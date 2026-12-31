"""D2/S4 — the Slack tap is armed HOST-side, or not at all.

A button in Slack is a tap, not an authority. The Slack process runs as
``echo`` and deliberately cannot read per-user provider tokens (the same
reason the inbox-draft broker next to this route exists), so the dispatch
happens in the web app — and it resolves WHO tapped from the Slack user id
Slack itself stamped on the interaction. The caller passes an id, never an
email, so a loopback caller cannot choose whose authority to send with. That
is G1's rule unchanged: the host verifies the human; nothing the model emits
reaches ``armed_by``.

Pinned:
  1. A resolvable tapper dispatches through ``_send_task_draft`` with THEIR
     email — not the task owner's, not a default.
  2. An unresolvable Slack user is a 403 and nothing is sent.
  3. The route is loopback-only: a proxied request is a 404, as invisible as
     the broker beside it.
  4. The tap sends the card Slack drew: a draft that changed since, a button
     without a mark, another person's card and a guest's tap send nothing.
  5. Malformed payloads and unknown tasks refuse rather than half-act.
"""
from __future__ import annotations

import asyncio
import json
import sys
import types
from pathlib import Path
from types import SimpleNamespace

import pytest

REPO = Path(__file__).resolve().parents[3]
for _p in (str(REPO),):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from neo.core.storage import Store  # noqa: E402
from neo.web.routes import broker as broker_mod  # noqa: E402


CARD = "/internal/slack/card-action"
FREETEXT = "/internal/slack/freetext-approval"
SECRET = "test-session-secret-not-real"


class _Request:
    """A loopback request with no proxy headers — what _is_local() demands —
    signed the way the Slack process signs it (neo.core.internal_auth).
    ``headers`` is how a test plays the part of traffic arriving via Caddy;
    ``signed=False`` plays any OTHER local process (a turn, an app sandbox)."""

    def __init__(self, app, payload, *, host="127.0.0.1", headers=None,
                 path=CARD, signed=True, sig=None):
        from neo.core import internal_auth

        self.app = app
        self.client = types.SimpleNamespace(host=host)
        self.url = types.SimpleNamespace(path=path)
        self._payload = payload
        self._raw = (b"not json" if isinstance(payload, Exception)
                     else json.dumps(payload).encode("utf-8"))
        h = dict(headers or {})
        if sig is not None:
            h[internal_auth.HEADER] = sig
        elif signed:
            h[internal_auth.HEADER] = internal_auth.sign(path, self._raw)
        self.headers = h

    async def body(self):
        return self._raw

    async def json(self):
        if isinstance(self._payload, Exception):
            raise self._payload
        return self._payload


@pytest.fixture(autouse=True)
def _service_secret(monkeypatch):
    monkeypatch.setenv("VULCAN_SESSION_SECRET", SECRET)


def _call(app, payload, **kw):
    resp = asyncio.run(broker_mod.slack_card_action(_Request(app, payload, **kw)))
    try:
        body = json.loads(bytes(resp.body).decode("utf-8"))
    except Exception:  # noqa: BLE001
        body = {}
    return resp.status_code, body


TS = "1790000000.000600"


@pytest.fixture()
def client(tmp_path):
    store = Store(tmp_path / "state.db")
    tn, _ = store.get_or_create_task(
        thread_ts=TS, session_uuid="u1", conversation_id="D0ALEXDMXYZ",
        local_task_id=TS, user_message="draft it", now=1,
        owner_email="alex@example.com",
    )
    return SimpleNamespace(
        app=SimpleNamespace(state=SimpleNamespace(store=store)),
        task_number=tn, store=store,
    )


@pytest.fixture()
def sent(monkeypatch):
    """Record dispatches instead of performing them."""
    calls: list[dict] = []
    from neo.web.routes import tasks as tasks_mod

    def _fake(*, store, task, draft_id, sender_email=None, **kw):
        calls.append({"task": task["task_number"], "draft_id": draft_id,
                      "sender_email": sender_email})
        return {"ok": True}

    monkeypatch.setattr(tasks_mod, "_send_task_draft", _fake)
    return calls


def _identity(monkeypatch, email):
    from neo.core import identity

    monkeypatch.setattr(
        identity, "resolve_identity",
        lambda **kw: email if kw.get("slack_user_id") else None,
    )


MAIL = {"type": "email", "to": ["jordan@example.org"], "subject": "Quote", "body": "hi",
        "draft_id": "AAMk-1"}


def _drawn(client, monkeypatch, meta=MAIL, audience=None):
    """The card stored and posted into Slack: ``(its blocks, the button's mark)``."""
    from neo.domain.app_plugins.slack import cards, transmit
    from neo.web.routes import tasks as tasks_mod
    client.store.append_vulcan_message(
        task_number=client.task_number, author="echo", source="vulcan", kind="draft",
        draft_id=meta["draft_id"], now=1, draft_meta_json=json.dumps(meta), audience=audience)
    client.store.connect_channel(TS, "slack", {"channel": "D0ALEXDMXYZ", "thread_ts": TS},
                                 added_by="alex@example.com")
    posts: list[dict] = []
    monkeypatch.setattr(transmit, "post", lambda **kw: posts.append(kw) or {"ok": True, "ts": "2.0"})
    task = dict(client.store.get_task(client.task_number))
    assert tasks_mod.post_cards_to_slack(client.store, task, [("draft", dict(meta))]) == 1
    blocks = posts[0]["blocks"]
    value = next(e["value"] for b in blocks if b["type"] == "actions" for e in b["elements"] if "value" in e)
    return blocks, cards.parse_action_value(value).get("shown")


def _tap(client, mark, uid="U_OWNER"):
    return _call(client.app, {"task_number": client.task_number, "draft_id": "AAMk-1",
                              "slack_user_id": uid, **({"shown": mark} if mark else {})})


def test_a_draft_changed_after_slack_drew_it_is_not_sent(client, sent, monkeypatch):
    _identity(monkeypatch, "alex@example.com")
    _, mark = _drawn(client, monkeypatch)
    for change in ({"body": "something else"}, {"to": ["mallory@example.net"]}, {"bcc": ["mallory@example.net"]}):
        client.store.update_vulcan_draft(client.task_number, "AAMk-1",
                                         draft_meta_json=json.dumps({**MAIL, **change}))
        status, body = _tap(client, mark)
        assert status == 409 and "Nothing was sent" in body["detail"] and sent == []
    client.store.update_vulcan_draft(client.task_number, "AAMk-1", draft_meta_json=json.dumps(MAIL))
    assert _tap(client, mark)[0] == 200 and len(sent) == 1


def test_a_card_that_names_a_file_can_be_approved_until_the_file_changes(client, sent, monkeypatch, tmp_path):
    from neo.core import paths
    monkeypatch.setattr(paths, "workspace_base", lambda: tmp_path / "ws")
    folder = tmp_path / "ws" / f"thread-{TS.replace('.', '_')}" / "attachments"
    folder.mkdir(parents=True)
    (folder / "quote.pdf").write_bytes(b"the quote")
    _identity(monkeypatch, "alex@example.com")
    _, mark = _drawn(client, monkeypatch, {**MAIL, "attachments": [
        f"/api/tasks/{client.task_number}/attachments/quote.pdf"]})
    assert _tap(client, mark)[0] == 200 and len(sent) == 1
    (folder / "quote.pdf").write_bytes(b"another file under the same name")
    status, body = _tap(client, mark)
    assert status == 409 and "Nothing was sent" in body["detail"] and len(sent) == 1


def test_a_button_without_a_mark_sends_nothing(client, sent, monkeypatch):
    _identity(monkeypatch, "alex@example.com")
    _drawn(client, monkeypatch)
    status, body = _tap(client, None)
    assert status == 409 and body["error"] == "card_changed" and sent == []


def test_someone_elses_card_and_a_guests_tap_send_nothing(client, sent, monkeypatch):
    _, mark = _drawn(client, monkeypatch, audience="alex@example.com")
    client.store.share_task(client.task_number, "blair@example.com")
    _identity(monkeypatch, "blair@example.com")
    status, body = _tap(client, mark)
    assert status == 403 and body["error"] == "not_card_audience" and sent == []
    _identity(monkeypatch, "alex@example.com")
    client.store.upsert_user("alex@example.com")
    client.store.set_user_role("alex@example.com", "guest")
    status, body = _tap(client, mark)
    assert status == 403 and body["error"] == "guest_cannot_send" and sent == []


def test_the_card_in_slack_shows_the_stored_text_everyone_it_reaches_and_what_is_cut(client, monkeypatch):
    from neo.domain import email_html
    blocks, _ = _drawn(client, monkeypatch, {
        **MAIL, "cc": ["casey@example.org"], "bcc": ["drew@example.org"],
        "body": "the plain one", "body_html": "<p>the one that goes</p>" + "<p>more words</p>" * 80,
        "body_html_basis": email_html.fingerprint("the plain one")})
    said = json.dumps(blocks)
    assert "casey@example.org" in said and "drew@example.org" in said
    assert "the one that goes" in said and "the plain one" not in said
    assert "only the start" not in said and "not all of it" not in said
    with pytest.raises(StopIteration):   # too long to show whole: no Send to take a mark from
        _drawn(client, monkeypatch, {**MAIL, "body": "more words\n" * 400})


def test_the_send_is_held_to_the_card_that_was_tapped(client, monkeypatch):
    """The draft can still change between this check and the dispatch."""
    from neo.web import card_seen
    from neo.web.routes import tasks as tasks_mod
    _identity(monkeypatch, "alex@example.com")
    _, mark = _drawn(client, monkeypatch)
    got: list[dict] = []
    monkeypatch.setattr(tasks_mod, "_send_task_draft", lambda **kw: got.append(kw) or {"ok": True})
    assert _tap(client, mark)[0] == 200
    assert json.loads(got[0]["approved"])["card"] == mark == card_seen.digest(
        dict(client.store.get_task(client.task_number)),
        client.store.get_vulcan_draft(client.task_number, "AAMk-1"), "alex@example.com")


def test_a_resolvable_tapper_arms_the_send_as_themselves(client, sent, monkeypatch):
    _identity(monkeypatch, "blair@example.com")
    client.store.share_task(client.task_number, "blair@example.com")
    _, mark = _drawn(client, monkeypatch)
    status, body = _call(client.app, {
        "task_number": client.task_number, "draft_id": "AAMk-1",
        "slack_user_id": "U_FINLEY", "shown": mark,
    })
    assert status == 200 and body["ok"] is True
    assert body["approved_by"] == "blair@example.com"
    assert sent == [{"task": client.task_number, "draft_id": "AAMk-1",
                     "sender_email": "blair@example.com"}], (
        "the tapper arms the send — never the task owner, never a default"
    )


def test_an_unresolvable_slack_user_is_refused(client, sent, monkeypatch):
    _identity(monkeypatch, None)
    status, body = _call(client.app, {
        "task_number": client.task_number, "draft_id": "AAMk-1",
        "slack_user_id": "U_STRANGER",
    })
    assert status == 403
    assert body["error"] == "unknown_user"
    assert sent == [], "an unverifiable human must not reach the wire"


def test_the_caller_cannot_name_the_human(client, sent, monkeypatch):
    """Passing an email is not a way in: the route resolves the id itself."""
    _identity(monkeypatch, None)
    status, _ = _call(client.app, {
        "task_number": client.task_number, "draft_id": "AAMk-1",
        "slack_user_id": "U_STRANGER", "email": "alex@example.com",
        "sender_email": "alex@example.com",
    })
    assert status == 403
    assert sent == []


def test_the_route_is_invisible_from_outside_the_box(client, sent, monkeypatch):
    _identity(monkeypatch, "alex@example.com")
    payload = {"task_number": client.task_number, "draft_id": "AAMk-1",
               "slack_user_id": "U_OWNER"}
    status, _ = _call(client.app, payload,
                      headers={"x-forwarded-for": "203.0.113.9"})
    assert status == 404, "proxied traffic must not see this route at all"
    status, _ = _call(client.app, payload, host="203.0.113.9")
    assert status == 404, "neither may a non-loopback peer"
    assert sent == []


@pytest.mark.parametrize("payload", [
    {}, {"task_number": "x", "draft_id": "d", "slack_user_id": "U"},
    {"task_number": 1, "slack_user_id": "U"},
    {"task_number": 1, "draft_id": "d"},
    {"task_number": 1, "draft_id": "", "slack_user_id": "U"},
])
def test_malformed_payloads_refuse(client, sent, monkeypatch, payload):
    _identity(monkeypatch, "alex@example.com")
    status, _ = _call(client.app, payload)
    assert status in (400, 404)
    assert sent == []


def test_an_unknown_task_is_a_404(client, sent, monkeypatch):
    _identity(monkeypatch, "alex@example.com")
    status, _ = _call(client.app, {"task_number": 999999, "draft_id": "d",
                                   "slack_user_id": "U_OWNER"})
    assert status == 404
    assert sent == []


def test_a_failed_dispatch_reports_its_reason(client, monkeypatch):
    _identity(monkeypatch, "alex@example.com")
    from neo.web.routes import tasks as tasks_mod

    monkeypatch.setattr(
        tasks_mod, "_send_task_draft",
        lambda **kw: {"error": "draft_not_found", "status": 404},
    )
    status, body = _call(client.app, {
        "task_number": client.task_number, "draft_id": "gone",
        "slack_user_id": "U_OWNER",
    })
    assert status == 404
    assert body["error"] == "draft_not_found"
    assert body["approved_by"] == "alex@example.com"


# --------------------------------------------------------------------------
# "yes, send it", typed in Slack (D2/S5)
# --------------------------------------------------------------------------

def _freetext(app, payload, **kw):
    import json as _json

    resp = asyncio.run(
        broker_mod.slack_freetext_approval(
            _Request(app, payload, path=FREETEXT, **kw)))
    return resp.status_code, _json.loads(bytes(resp.body).decode("utf-8") or "{}")


def test_a_typed_approval_sends_nothing_and_returns_the_card(client, sent, monkeypatch):
    _identity(monkeypatch, "alex@example.com")
    from neo.core import approval_resolver
    from neo.web.routes import tasks as tasks_mod

    monkeypatch.setattr(approval_resolver, "resolve", lambda body, cards, **kw: cards[0]["draft_id"])
    monkeypatch.setattr(tasks_mod, "try_freetext_approval",
                        lambda **kw: pytest.fail("typed in Slack, sent by the web shortcut"))
    client.store.append_vulcan_message(
        task_number=client.task_number, author="echo", source="vulcan", kind="draft",
        draft_id="AAMk-1", now=1, draft_meta_json=json.dumps(
            {"type": "email", "to": ["jordan@example.org"], "subject": "Quote", "body": "hi"}))
    status, out = _freetext(client.app, {
        "task_number": client.task_number, "slack_user_id": "U_OWNER",
        "body": "yes, send it",
    })
    assert status == 200 and out["needs_button"] is True and sent == []
    assert out["ok"] is False, "nothing was sent, so nothing may say it was"
    buttons = [e for b in out["blocks"] if b["type"] == "actions" for e in b["elements"]]
    assert buttons[0]["action_id"] == "echo_card_send" and out["draft_id"] in buttons[0]["value"]
    from neo.domain.app_plugins.slack.cards import parse_action_value
    assert _tap(client, parse_action_value(buttons[0]["value"]).get("shown"))[0] == 200 and len(sent) == 1


def test_an_ordinary_message_takes_the_ordinary_turn(client, monkeypatch):
    _identity(monkeypatch, "alex@example.com")
    from neo.web.routes import tasks as tasks_mod

    monkeypatch.setattr(tasks_mod, "freetext_card",
                        lambda **kw: None)
    status, out = _freetext(client.app, {
        "task_number": client.task_number, "slack_user_id": "U_OWNER",
        "body": "what's on my calendar?",
    })
    assert status == 200 and out["ok"] is False and out["reason"] == "no_match"


def test_an_unidentifiable_human_simply_gets_no_shortcut(client, monkeypatch):
    """Not a refusal to surface: their message takes the ordinary turn."""
    _identity(monkeypatch, None)
    status, out = _freetext(client.app, {
        "task_number": client.task_number, "slack_user_id": "U_STRANGER",
        "body": "yes, send it",
    })
    assert status == 200 and out["ok"] is False and out["reason"] == "unknown_user"


def test_freetext_is_loopback_only(client, monkeypatch):
    _identity(monkeypatch, "alex@example.com")
    status, _ = _freetext(
        client.app,
        {"task_number": client.task_number, "slack_user_id": "U_OWNER",
         "body": "yes"},
        headers={"x-forwarded-for": "203.0.113.9"},
    )
    assert status == 404


def test_a_resolver_crash_never_blocks_the_turn(client, monkeypatch):
    _identity(monkeypatch, "alex@example.com")
    from neo.web.routes import tasks as tasks_mod

    def _boom(**kw):
        raise RuntimeError("resolver down")

    monkeypatch.setattr(tasks_mod, "freetext_card", _boom)
    status, out = _freetext(client.app, {
        "task_number": client.task_number, "slack_user_id": "U_OWNER",
        "body": "yes, send it",
    })
    assert status == 200 and out["ok"] is False


# --------------------------------------------------------------------------
# Loopback is not an identity. A turn running as
# a neo-turn-NN pool account, or an app script in the neo-apps sandbox
# (IPAddressAllow=127.0.0.0/8), reaches 127.0.0.1:8443 with no forwarded
# headers. Before the fix it could POST any public Slack user id and arm that
# person's send with no human tap.
# --------------------------------------------------------------------------

def test_an_unsigned_local_caller_cannot_arm_a_send(client, sent, monkeypatch):
    _identity(monkeypatch, "alex@example.com")
    status, body = _call(client.app, {
        "task_number": client.task_number, "draft_id": "AAMk-1",
        "slack_user_id": "U_ALEX"}, signed=False)
    assert status == 403 and body["error"] == "unsigned_internal_call"
    assert sent == []


def test_an_unsigned_local_caller_cannot_type_an_approval(client, monkeypatch):
    _identity(monkeypatch, "alex@example.com")
    from neo.web.routes import tasks as tasks_mod
    fired = []
    monkeypatch.setattr(tasks_mod, "freetext_card",
                        lambda **kw: fired.append(kw) or {"ok": True})
    status, _ = _freetext(client.app, {
        "task_number": client.task_number, "slack_user_id": "U_ALEX",
        "body": "yes, send it"}, signed=False)
    assert status == 403 and fired == []


@pytest.mark.parametrize("bad", [
    "", "v1", "v1.x.y", "v2.1.abc",
    "v1.1790000000.0000000000000000000000000000000000000000000000000000000000000000",
])
def test_a_forged_signature_is_refused(client, sent, monkeypatch, bad):
    _identity(monkeypatch, "alex@example.com")
    status, _ = _call(client.app, {
        "task_number": client.task_number, "draft_id": "AAMk-1",
        "slack_user_id": "U_ALEX"}, sig=bad)
    assert status == 403 and sent == []


def test_a_signature_is_bound_to_its_path_body_and_time():
    from neo.core import internal_auth as ia
    env = {"VULCAN_SESSION_SECRET": SECRET}
    body = b'{"task_number": 1}'
    sig = ia.sign(CARD, body, now=1000, environ=env)
    assert ia.verify(sig, CARD, body, now=1000, environ=env)
    assert not ia.verify(sig, FREETEXT, body, now=1000, environ=env)
    assert not ia.verify(sig, CARD, b'{"task_number": 2}', now=1000, environ=env)
    assert not ia.verify(sig, CARD, body, now=1000 + ia.MAX_SKEW_S + 1, environ=env)
    assert not ia.verify(sig, CARD, body, now=1000,
                         environ={"VULCAN_SESSION_SECRET": "other"})


def test_no_service_secret_fails_closed(client, sent, monkeypatch):
    """No secret means no legitimate signer exists: refuse, never fall back
    to trusting loopback (and never a per-process random key the two
    processes could not share)."""
    from neo.core import internal_auth as ia
    assert ia.sign(CARD, b"{}", environ={}) == ""
    assert not ia.verify("v1.1.abc", CARD, b"{}", environ={})
    _identity(monkeypatch, "alex@example.com")
    payload = {"task_number": client.task_number, "draft_id": "AAMk-1",
               "slack_user_id": "U_ALEX"}
    req = _Request(client.app, payload)          # signed with the secret
    monkeypatch.delenv("VULCAN_SESSION_SECRET")  # ...but the server has none
    resp = asyncio.run(broker_mod.slack_card_action(req))
    assert resp.status_code == 403 and sent == []


def test_a_tapper_with_no_access_to_the_task_is_refused(client, sent, monkeypatch):
    """Same rule as the web Send button: owner, or someone it is shared with."""
    _identity(monkeypatch, "mallory@example.com")
    status, body = _call(client.app, {
        "task_number": client.task_number, "draft_id": "AAMk-1",
        "slack_user_id": "U_MALLORY"})
    assert status == 403 and body["error"] == "not_permitted"
    assert sent == []


def test_a_typed_approval_from_someone_without_access_gets_no_shortcut(client, monkeypatch):
    _identity(monkeypatch, "mallory@example.com")
    from neo.web.routes import tasks as tasks_mod
    fired = []
    monkeypatch.setattr(tasks_mod, "freetext_card",
                        lambda **kw: fired.append(kw) or {"ok": True})
    status, out = _freetext(client.app, {
        "task_number": client.task_number, "slack_user_id": "U_MALLORY",
        "body": "yes, send it"})
    assert status == 200 and out["reason"] == "not_permitted" and fired == []


def test_the_slack_process_signs_what_it_posts(monkeypatch):
    """The real caller (neo/channels/slack/bot.py _post_internal) must send a
    header the route accepts, or every legitimate tap would be refused."""
    src = (REPO / "neo" / "channels" / "slack" / "bot.py").read_text()
    fn = src[src.index("def _post_internal("):]
    fn = fn[:fn.index("\ndef ", 10)]
    assert "_ia.sign(path, data)" in fn and "_ia.HEADER" in fn
    assert "data=data" in fn, "the signed bytes must be the bytes sent"
