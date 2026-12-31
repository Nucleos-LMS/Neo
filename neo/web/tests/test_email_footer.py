"""Per-user, per-provider email footers.

"can we add a footer in system settings which can be set against email
providers for user plus provider combos?"

Pins: storage round-trip + sanitize (script stripped, partial merge, delete on
empty); apply_footer idempotency; every send leg in draft_send (m365 in-place
draft, m365 send_mail, Gmail via a google_<slug>, Neo-voiced = NO footer, a
user without a footer unchanged); and the inbox-draft broker.
"""
from __future__ import annotations

import asyncio
import base64
import email
import json
import sys
import time
import types
from pathlib import Path

import pytest

_ROOT = Path(__file__).resolve().parents[1]          # neo/
sys.path.insert(0, str(_ROOT.parent))                 # repo root

from neo.domain import draft_send  # noqa: E402
from neo.domain import email_footer as EF  # noqa: E402
from neo.web.tests._modswap import modswap as _modswap  # noqa: E402

USER = "alex@example.com"
OTHER = "sam@example.com"
M365_FOOTER = "<div>Alex Example</div><div>CEO, Example Co</div>"
GOOGLE_FOOTER = "<div>Alex, personal</div>"


@pytest.fixture
def store(tmp_path, monkeypatch):
    from neo.core.storage import Store
    db = tmp_path / "state.db"
    monkeypatch.setenv("NEO_STATE_DB", str(db))
    return Store(db)


def _set(store, email_addr, footers):
    return store.set_user_settings(email_addr, {"email_footers": footers},
                                   now=int(time.time()))


# --------------------------------------------------------------- storage ---

def test_default_is_empty_dict(store):
    assert store.get_user_settings(USER)["email_footers"] == {}


def test_round_trip_and_partial_merge(store):
    _set(store, USER, {"m365": M365_FOOTER})
    merged = _set(store, USER, {"google_altpersonal": GOOGLE_FOOTER})
    # Saving the Google footer did NOT wipe the m365 one.
    assert merged["email_footers"] == {
        "m365": M365_FOOTER, "google_altpersonal": GOOGLE_FOOTER}
    assert store.get_user_settings(USER)["email_footers"]["m365"] == M365_FOOTER
    # Per user: nobody else inherits it.
    assert store.get_user_settings(OTHER)["email_footers"] == {}


def test_empty_string_deletes_only_that_provider(store):
    _set(store, USER, {"m365": M365_FOOTER, "google_x": GOOGLE_FOOTER})
    merged = _set(store, USER, {"m365": ""})
    assert merged["email_footers"] == {"google_x": GOOGLE_FOOTER}


def test_bad_provider_keys_dropped(store):
    merged = _set(store, USER, {"M365": M365_FOOTER, "yahoo": "x",
                                "google_ok": "y", "../etc": "z"})
    # Keys are lowercased before the shape check, so "M365" lands as m365.
    assert set(merged["email_footers"]) == {"m365", "google_ok"}


def test_sanitize_strips_script_handlers_and_js_urls(store):
    dirty = ('<div onclick="steal()">Alex<script>alert(1)</script></div>'
             '<a href="javascript:alert(1)">x</a><a href="https://ok.test">ok</a>'
             '<iframe src="https://evil.test">frame</iframe><style>p{}</style>'
             '<img src="https://ok.test/logo.png" onerror="x()">')
    saved = _set(store, USER, {"m365": dirty})["email_footers"]["m365"]
    low = saved.lower()
    for bad in ("<script", "alert(", "onclick", "onerror", "javascript:",
                "<iframe", "<style", "frame"):
        assert bad not in low, (bad, saved)
    assert 'href="https://ok.test"' in saved
    assert 'src="https://ok.test/logo.png"' in saved


def test_plain_text_footer_becomes_html():
    out = EF.sanitize_footer("Alex Example\nhttps://example.com")
    assert out == 'Alex Example<br><a href="https://example.com">https://example.com</a>'


def test_oversize_footer_keeps_prior_value(store):
    _set(store, USER, {"m365": M365_FOOTER})
    huge = "<div>" + ("x" * (EF.MAX_FOOTER_BYTES + 10)) + "</div>"
    assert _set(store, USER, {"m365": huge})["email_footers"]["m365"] == M365_FOOTER


# ----------------------------------------------------------- apply_footer ---

def test_apply_footer_twice_equals_once():
    once = EF.apply_footer("<p>Hello</p>", M365_FOOTER)
    assert once != "<p>Hello</p>"
    assert 'data-neo-footer="1"' in once and "CEO, Example Co" in once
    assert EF.apply_footer(once, M365_FOOTER) == once


def test_apply_footer_skips_when_mirror_returned_footer_as_text():
    # The live mirror strips tags: the footer comes back as card text with the
    # <div>s joined. Re-rendering that to HTML must not add a second footer.
    mirrored = draft_send._text_to_html("Hello\n\nAlex ExampleCEO, Example Co")
    assert EF.apply_footer(mirrored, M365_FOOTER) == mirrored


def test_apply_footer_noop_without_footer():
    assert EF.apply_footer("<p>Hi</p>", "") == "<p>Hi</p>"
    assert EF.apply_footer("<p>Hi</p>", None) == "<p>Hi</p>"


def test_provider_for_meta():
    assert EF.provider_for_meta({"send_as": "echo", "send_via": "google_x"}) is None
    assert EF.provider_for_meta({"send_as": "user", "send_via": "google_X"}) == "google_x"
    assert EF.provider_for_meta({"send_as": "user"}) == "m365"
    assert EF.provider_for_meta({}) == "m365"


# ------------------------------------------------------ draft_send legs ---

class FakeGraph:
    calls: list = []

    def __init__(self, *_a, **_kw):
        pass

    def update_draft(self, did, **kw):
        FakeGraph.calls.append(("update_draft", did, kw))
        FakeGraph.to = kw.get("to") or []
        return {}

    def _graph_call(self, method, path, **_kw):
        """The send reads the draft back before it goes out: no files, the card's people."""
        assert method == "GET"
        if "/attachments" in path:
            return {"value": []}
        return {"isDraft": True, "toRecipients": [{"emailAddress": {"address": a}} for a in FakeGraph.to]}

    def send_draft(self, did):
        FakeGraph.calls.append(("send_draft", did, {}))

    def send_mail(self, **kw):
        FakeGraph.calls.append(("send_mail", None, kw))

    def delete_message(self, did):
        FakeGraph.calls.append(("delete_message", did, {}))


@pytest.fixture
def graph(monkeypatch):
    FakeGraph.calls = []
    _modswap(monkeypatch, "ms_graph",
                        types.SimpleNamespace(GraphClient=FakeGraph))
    monkeypatch.setattr(draft_send, "_delegated_token_path", lambda meta: None)
    return FakeGraph


def _meta(**over):
    m = {"type": "email", "send_as": "user", "to": ["member_f@agency.test"],
         "subject": "Re: Plan", "body": "Hello Member_f,\n\nSounds good.",
         "_sender_email": USER}
    m.update(over)
    return m


def _html_of(graph, kind):
    for k, _did, kw in graph.calls:
        if k == kind:
            return kw.get("body") if kind == "update_draft" else kw.get("html")
    raise AssertionError(f"no {kind} call: {graph.calls}")


def test_m365_in_place_draft_gets_footer(store, graph):
    _set(store, USER, {"m365": M365_FOOTER, "google_altpersonal": GOOGLE_FOOTER})
    draft_send._send_email_reply(_meta(draft_id="AAMkReal123"))
    html = _html_of(graph, "update_draft")
    assert "CEO, Example Co" in html and 'data-neo-footer="1"' in html
    assert "Alex, personal" not in html  # the Google footer is not the m365 one
    assert [c[0] for c in graph.calls] == ["update_draft", "send_draft"]


def test_m365_in_place_does_not_double_mirrored_footer(store, graph):
    _set(store, USER, {"m365": M365_FOOTER})
    body = "Hello Member_f,\n\nSounds good.\n\nAlex Example\nCEO, Example Co"
    draft_send._send_email_reply(_meta(draft_id="AAMkReal123", body=body))
    html = _html_of(graph, "update_draft")
    assert html.count("CEO, Example Co") == 1
    assert "data-neo-footer" not in html


def test_m365_send_mail_gets_footer(store, graph):
    _set(store, USER, {"m365": M365_FOOTER})
    draft_send._send_email_reply(_meta(draft_id="emailreply-1"))
    html = _html_of(graph, "send_mail")
    assert "CEO, Example Co" in html


def test_user_without_footer_is_unchanged(store, graph):
    _set(store, OTHER, {"m365": M365_FOOTER})  # someone ELSE has one
    draft_send._send_email_reply(_meta(draft_id="AAMkReal123"))
    html = _html_of(graph, "update_draft")
    assert html == draft_send._text_to_html("Hello Member_f,\n\nSounds good.")


def test_sender_is_who_tapped_send_not_owner(store, graph):
    _set(store, OTHER, {"m365": "<div>Sam Footer</div>"})
    draft_send._send_email_reply(_meta(draft_id="AAMkReal123", _sender_email=OTHER))
    assert "Sam Footer" in _html_of(graph, "update_draft")


class _Gmail:
    def __init__(self):
        self.calls = []

    def users(self):
        return self

    def drafts(self):
        return self

    def messages(self):
        return self

    def get(self, **kw):
        return _Exec({"message": {"threadId": "t1", "payload": {}}})

    def update(self, **kw):
        self.calls.append(("drafts.update", kw))
        return _Exec({})

    def send(self, **kw):
        kind = "drafts.send" if set(kw.get("body", {})) == {"id"} else "messages.send"
        self.calls.append((kind, kw))
        return _Exec({})


class _Exec:
    def __init__(self, r):
        self._r = r

    def execute(self):
        return self._r


def _gmail_parts(raw_b64):
    msg = email.message_from_bytes(base64.urlsafe_b64decode(raw_b64))
    out = {}
    for part in msg.walk():
        if part.get_content_type() in ("text/plain", "text/html"):
            out[part.get_content_type()] = part.get_payload(decode=True).decode()
    return out


def test_gmail_leg_gets_its_google_footer_not_m365(store, graph, monkeypatch):
    _set(store, USER, {"m365": M365_FOOTER, "google_altpersonal": GOOGLE_FOOTER})
    svc = _Gmail()
    monkeypatch.setattr(draft_send, "_gmail_client", lambda meta, slug: svc)
    monkeypatch.setattr(draft_send, "_gmail_account_email", lambda meta: None)
    draft_send._send_email_reply(_meta(send_via="google_altpersonal",
                                       draft_id="emailreply-g"))
    sent = [kw for k, kw in svc.calls if k == "messages.send"]
    assert sent, svc.calls
    parts = _gmail_parts(sent[0]["body"]["raw"])
    assert "Alex, personal" in parts["text/html"]
    assert "Alex, personal" in parts["text/plain"]
    assert "CEO, Example Co" not in parts["text/html"]
    assert graph.calls == []  # never touched Graph


def test_echo_voiced_send_gets_no_footer(store, graph, monkeypatch):
    _set(store, USER, {"m365": M365_FOOTER})
    sent = {}

    class _App:
        def list_inbox(self, top=50):
            return []

        def list_sent(self, top=50):
            return []

        def send_mail(self, **kw):
            sent.update(kw)

    from neo.domain import email_app
    monkeypatch.setattr(email_app, "AppOnlyGraphClient", lambda: _App())
    monkeypatch.setattr(email_app, "echo_mailbox", lambda: "neo@example.com")
    monkeypatch.setattr(draft_send, "_staging_attachments", lambda *a, **k: [])
    draft_send._send_email_reply(_meta(send_as="echo", draft_id="emailreply-e"))
    assert sent, "echo path did not send"
    assert "CEO, Example Co" not in sent["body_html"]
    assert "data-neo-footer" not in sent["body_html"]


# ----------------------------------------------------------------- broker ---

class BrokerGraph:
    last: dict = {}

    def __init__(self, *_a, **_kw):
        self.draft = {"id": "d1", "subject": "Re: x", "toRecipients": [],
                      "ccRecipients": []}

    def create_draft(self, **kw):
        BrokerGraph.last = {"op": "create", **kw}
        return self.draft

    def get_mail(self, _mid):
        return self.draft

    def update_draft(self, _mid, **kw):
        if "body" in kw:
            BrokerGraph.last = {"op": "update", **kw}
        return self.draft


class _Req:
    def __init__(self, app, payload, token):
        self.app = app
        self.client = types.SimpleNamespace(host="127.0.0.1")
        self.headers = {"X-Neo-Turn-Token": token}
        self._payload = payload

    async def json(self):
        return self._payload


def _broker(store, tmp_path, monkeypatch, payload):
    from neo.web.routes import broker as B
    from neo.core import turn_principal as tp
    store.get_or_create_task(
        thread_ts="web-1", session_uuid="s1", conversation_id="web-1",
        local_task_id="web-1", user_message="reply", now=int(time.time()),
        task_kind="dm_claude", owner_email=USER,
    )
    tok = tmp_path / "ms_graph.json"
    tok.write_text("{}")
    _modswap(monkeypatch, "connections",
                        types.SimpleNamespace(token_path=lambda *_a, **_k: tok))
    _modswap(monkeypatch, "ms_graph",
                        types.SimpleNamespace(GraphClient=BrokerGraph))
    BrokerGraph.last = {}
    tn = store.get_task_by_thread_ts("web-1")["task_number"]
    app = types.SimpleNamespace(state=types.SimpleNamespace(store=store))
    resp = asyncio.run(B.broker_inbox_draft(
        _Req(app, {"workspace": "thread-web-1", **payload}, tp.mint(tn, USER))))
    out = json.loads(resp.body.decode())
    assert out.get("ok"), out
    return BrokerGraph.last


def test_broker_new_draft_carries_m365_footer(store, tmp_path, monkeypatch):
    _set(store, USER, {"m365": M365_FOOTER})
    last = _broker(store, tmp_path, monkeypatch,
                   {"message_id": "m1", "body": "Here you go."})
    assert last["op"] == "create" and last.get("body_is_html") is True
    assert "Here you go." in last["body"] and "CEO, Example Co" in last["body"]


def test_broker_update_is_idempotent(store, tmp_path, monkeypatch):
    _set(store, USER, {"m365": M365_FOOTER})
    body = EF.apply_footer("<p>Here you go.</p>", M365_FOOTER)
    last = _broker(store, tmp_path, monkeypatch,
                   {"update_draft_id": "d1", "body": body})
    assert last["op"] == "update" and last["body"].count("CEO, Example Co") == 1


def test_broker_without_footer_passes_body_through(store, tmp_path, monkeypatch):
    last = _broker(store, tmp_path, monkeypatch,
                   {"message_id": "m1", "body": "Here you go."})
    assert last["body"] == "Here you go." and "body_is_html" not in last
