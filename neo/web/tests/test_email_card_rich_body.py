"""Rich (HTML) bodies on email draft cards.

"body" stays plain text (editor + fallback); an optional "body_html" carries
tables. Pins:
  * the sanitizer strips script / on* handlers / javascript: URLs, keeps tables;
  * an UNEDITED card sends body_html on every leg (m365 in-place draft — the
    one that used to overwrite an Outlook draft's tables with flattened
    text — m365 send_mail, Gmail, Neo-voiced);
  * a HUMAN-EDITED plain body wins: the stale HTML is ignored at send and
    forgotten by the card-edit path;
  * the Send snapshot echoing an unchanged body does not flatten the provider
    draft;
  * the thread projection only shows body_html when Send would send it.

No real mail: Graph, Gmail and the app-only client are fakes.
"""
from __future__ import annotations

import base64
import email
import json
import sys
from neo.web.tests._modswap import modswap as _modswap  # noqa: E402
import time
import types
from pathlib import Path

import pytest

_ROOT = Path(__file__).resolve().parents[1]          # neo/
sys.path.insert(0, str(_ROOT.parent))                 # repo root

from neo.domain import draft_send  # noqa: E402
from neo.domain import email_html as EH  # noqa: E402

USER = "alex@example.com"
TABLE = ('<p>Hi Riley,</p><table border="1"><tr><th>Site</th><th>Count</th></tr>'
         '<tr><td>North</td><td>3</td></tr></table>')
PLAIN = "Hi Riley,\n\nSite | Count\nNorth | 3"


# ------------------------------------------------------------- sanitizer ---

def test_sanitizer_strips_script_onerror_and_js_urls():
    dirty = ('<table><tr><td onclick="x()">ok</td></tr></table>'
             '<script>alert(1)</script><img src=x onerror="alert(2)">'
             '<style>td{}</style><a href="javascript:alert(3)">bad</a>'
             '<a href="https://ok.test/a" onmouseover="y()">good</a>'
             '<span style="color: red; background: url(http://evil/x)">s</span>')
    out = EH.sanitize_html(dirty)
    for bad in ("script", "alert", "onclick", "onerror", "onmouseover",
                "<img", "<style", "javascript:", "url("):
        assert bad not in out, (bad, out)
    assert "<table><tr><td>ok</td></tr></table>" in out
    assert 'href="https://ok.test/a"' in out
    assert 'style="color: red"' in out


def test_stamp_pins_and_any_word_change_unpins():
    m = EH.stamp({"type": "email", "body": PLAIN, "body_html": TABLE + "<script>x</script>"})
    assert "<script" not in m["body_html"]
    assert EH.rich_html(m) and "<table" in EH.rich_html(m)
    # Whitespace-only differences are not an edit (a client trimming).
    assert EH.rich_html({**m, "body": "  " + PLAIN.replace("\n\n", "\n") + "\n"})
    # A changed word is.
    assert EH.rich_html({**m, "body": PLAIN.replace("3", "4")}) is None
    # Unstamped body_html never sends.
    assert EH.rich_html({"body": PLAIN, "body_html": TABLE}) is None


def test_stamp_fills_a_missing_plain_body():
    m = EH.stamp({"type": "email", "body_html": TABLE})
    assert "Site | Count" in m["body"] and EH.rich_html(m)


# ------------------------------------------------------ draft_send legs ---

@pytest.fixture
def store(tmp_path, monkeypatch):
    from neo.core.storage import Store
    db = tmp_path / "state.db"
    monkeypatch.setenv("NEO_STATE_DB", str(db))
    return Store(db)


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
    m = {"type": "email", "send_as": "user", "to": ["riley@agency.test"],
         "subject": "Re: Plan", "body": PLAIN, "body_html": TABLE,
         "_sender_email": USER}
    m.update(over)
    return EH.stamp(m) if "body_html" in over or "body" not in over else m


def _sent_html(graph, kind):
    for k, _did, kw in graph.calls:
        if k == kind:
            return kw.get("body") if kind == "update_draft" else kw.get("html")
    raise AssertionError(f"no {kind} call: {graph.calls}")


def test_unedited_rich_body_is_what_the_outlook_draft_sends(store, graph):
    draft_send._send_email_reply(_meta(draft_id="AAMkReal123"))
    html = _sent_html(graph, "update_draft")
    assert "<table" in html and "<td>North</td>" in html
    assert [c[0] for c in graph.calls] == ["update_draft", "send_draft"]


def test_human_edited_plain_body_wins_over_stale_html(store, graph):
    meta = _meta(draft_id="AAMkReal123")
    meta["body"] = "Hi Riley,\n\nNumbers changed, call me."  # the human's edit
    draft_send._send_email_reply(meta)
    html = _sent_html(graph, "update_draft")
    assert "<table" not in html
    assert html == draft_send._text_to_html("Hi Riley,\n\nNumbers changed, call me.")


def test_send_mail_leg_sends_rich_body(store, graph):
    draft_send._send_email_reply(_meta(draft_id="emailreply-1"))
    assert "<table" in _sent_html(graph, "send_mail")


def test_viewer_rewrite_is_an_edit_too(store, graph, monkeypatch):
    # A per-viewer body (draft_voice) differs from the pinned one: the person
    # saw plain text, so plain text sends.
    # The real env_guard refuses send_draft under pytest; every transport
    # below it is a fake here, so let the dispatch run.
    monkeypatch.setattr(draft_send, "assert_can_send", lambda kind: None)
    monkeypatch.setattr(draft_send, "_viewer_body",
                        lambda task, draft, clicker: "Hi Riley, from Sam.")
    meta = _meta(draft_id="AAMkReal123")
    draft_send.send_draft(task={"task_number": 1},
                          draft={"draft_meta_json": json.dumps(meta)},
                          sender_email=USER)
    assert "<table" not in _sent_html(graph, "update_draft")


class _Gmail:
    def __init__(self):
        self.calls = []

    def users(self):
        return self

    def drafts(self):
        return self

    def messages(self):
        return self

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
    return {p.get_content_type(): p.get_payload(decode=True).decode()
            for p in msg.walk() if p.get_content_type() in ("text/plain", "text/html")}


def test_gmail_leg_sends_rich_html_and_plain_alternative(store, graph, monkeypatch):
    svc = _Gmail()
    monkeypatch.setattr(draft_send, "_gmail_client", lambda meta, slug: svc)
    monkeypatch.setattr(draft_send, "_gmail_account_email", lambda meta: None)
    draft_send._send_email_reply(_meta(send_via="google_x", draft_id="emailreply-g"))
    sent = [kw for k, kw in svc.calls if k == "messages.send"]
    parts = _gmail_parts(sent[0]["body"]["raw"])
    assert "<table" in parts["text/html"]
    assert "Site | Count" in parts["text/plain"]
    assert graph.calls == []


def test_gmail_leg_edited_body_wins(store, graph, monkeypatch):
    svc = _Gmail()
    monkeypatch.setattr(draft_send, "_gmail_client", lambda meta, slug: svc)
    monkeypatch.setattr(draft_send, "_gmail_account_email", lambda meta: None)
    meta = _meta(send_via="google_x", draft_id="emailreply-g")
    meta["body"] = "Totally rewritten."
    draft_send._send_email_reply(meta)
    sent = [kw for k, kw in svc.calls if k == "messages.send"]
    assert "<table" not in _gmail_parts(sent[0]["body"]["raw"])["text/html"]


def test_echo_voiced_send_carries_rich_body(store, graph, monkeypatch):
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
    assert "<table" in sent["body_html"]


# ------------------------------------------------------- card edit path ---

class _Store:
    def __init__(self, meta):
        self.row = {"draft_meta_json": json.dumps(meta), "draft_id": meta.get("draft_id")}
        self.updated = None

    def get_vulcan_draft(self, tn, did):
        return self.row

    def update_vulcan_draft(self, tn, did, *, draft_meta_json, body=None, now=None):
        self.updated = json.loads(draft_meta_json)
        self.row = {**self.row, "draft_meta_json": draft_meta_json}


@pytest.fixture
def provider(monkeypatch):
    from neo.web.routes import tasks as T
    pushed = []
    monkeypatch.setattr(T, "_send_module", lambda: types.SimpleNamespace(
        update_draft=lambda *, task, draft, fields: pushed.append(dict(fields))))
    return T, pushed


def test_snapshot_echo_of_unchanged_body_keeps_rich_and_does_not_flatten(provider):
    T, pushed = provider
    st = _Store(_meta(draft_id="AAMkReal123"))
    out = T._update_task_draft(store=st, task={"task_number": 1}, draft_id="AAMkReal123",
                               fields={"to": ["riley@agency.test"], "body": PLAIN + "\n"})
    assert out.get("ok"), out
    assert pushed and "body" not in pushed[0]      # provider draft not flattened
    assert EH.rich_html(st.updated)                # still sends the table


def test_card_edit_of_plain_body_forgets_rich(provider):
    T, pushed = provider
    st = _Store(_meta(draft_id="AAMkReal123"))
    T._update_task_draft(store=st, task={"task_number": 1}, draft_id="AAMkReal123",
                         fields={"body": "Hi Riley,\n\nNew words."})
    assert pushed[0]["body"] == "Hi Riley,\n\nNew words."
    assert "body_html" not in st.updated and "body_html_basis" not in st.updated
    assert st.updated["body"] == "Hi Riley,\n\nNew words."


# -------------------------------------------------------- projection ---

def _row(meta):
    return {"id": 1, "kind": "draft", "author": "echo", "task_number": 1,
            "draft_id": meta.get("draft_id") or "x", "draft_meta_json": json.dumps(meta)}


def test_projection_shows_rich_only_when_send_would_send_it():
    from neo.web.routes.tasks import _project_message
    meta = _meta(draft_id="AAMkReal123")
    meta["body_html"] += '<img src=x onerror="alert(1)">'  # stored dirt
    shown = _project_message(_row(meta))["draft_meta"]
    assert "<table" in shown["body_html"] and "onerror" not in shown["body_html"]
    assert "body_html_basis" not in shown
    edited = {**meta, "body": "edited"}
    assert "body_html" not in _project_message(_row(edited))["draft_meta"]


# ------------------------------------------- rich body EDITED on the card ---
# The card edits body_html in place. The edit is sanitized, the plain body is derived
# from it, the pin moves to that plain body, the provider draft gets the HTML,
# and Send transmits exactly the edit.

EDITED = ('<p>Hi Riley,</p><table border="1"><tr><th>Site</th><th>Count</th></tr>'
          '<tr><td>North</td><td>7</td></tr></table>')


def _edit(T, st, fields):
    return T._update_task_draft(store=st, task={"task_number": 1},
                                draft_id="AAMkReal123", fields=fields)


def test_rich_edit_is_sanitized_repinned_and_pushed(provider):
    T, pushed = provider
    st = _Store(_meta(draft_id="AAMkReal123"))
    dirty = EDITED.replace("<td>7</td>", '<td onclick="x()">7<img src=x onerror="alert(1)"></td>')
    dirty += "<script>alert(2)</script>"
    out = _edit(T, st, {"body_html": dirty, "body": "stale client mirror"})
    assert out.get("ok"), out
    stored = st.updated["body_html"]
    for bad in ("script", "alert", "onclick", "onerror", "<img"):
        assert bad not in stored, (bad, stored)
    assert "<td>7</td>" in stored
    # Plain body derived from the HTML (the client's mirror is superseded) ...
    assert "North | 7" in st.updated["body"] and "stale" not in st.updated["body"]
    # ... and the pin moved to it: Send would transmit the edit.
    assert EH.rich_html(st.updated) == stored
    # Provider got the sanitized HTML.
    assert pushed and pushed[0]["body_html"] == stored
    assert "onerror" not in pushed[0]["body_html"]
    # The canonical answer hands the edit back for the card.
    assert out["draft"]["body_html"] == stored


def test_rich_edit_echo_is_not_an_edit(provider):
    T, pushed = provider
    st = _Store(_meta(draft_id="AAMkReal123"))
    rich = EH.rich_html(st.updated or json.loads(st.row["draft_meta_json"]))
    _edit(T, st, {"body_html": rich, "subject": "Re: Plan"})
    assert pushed and "body" not in pushed[0] and "body_html" not in pushed[0]


def test_empty_body_html_switches_to_plain(provider):
    T, pushed = provider
    st = _Store(_meta(draft_id="AAMkReal123"))
    _edit(T, st, {"body_html": ""})
    assert "body_html" not in st.updated and "body_html_basis" not in st.updated
    assert st.updated["body"] == PLAIN
    # The unchanged plain body is not re-pushed (an unchanged body
    # echo must never clobber a newer provider edit); Send writes the plain
    # body onto the draft. No HTML goes to the provider either.
    assert not any("body" in p or "body_html" in p for p in pushed)
    assert EH.rich_html(st.updated) is None


def test_formatting_only_rich_edit_still_pushes_html(provider):
    # Bolding a word leaves the plain text identical: the 4042 echo guard drops
    # the plain body, but the HTML edit must still reach the provider + pin.
    T, pushed = provider
    st = _Store(_meta(draft_id="AAMkReal123"))
    bolded = TABLE.replace("<td>North</td>", "<td><b>North</b></td>")
    _edit(T, st, {"body_html": bolded})
    assert "<b>North</b>" in pushed[0]["body_html"]
    assert EH.rich_html(st.updated) and "<b>North</b>" in EH.rich_html(st.updated)


def test_rich_edit_reaches_outlook_as_html(monkeypatch):
    from neo.web.routes import tasks as T
    calls = []

    class G:
        def update_draft(self, did, **kw):
            calls.append((did, kw))

    monkeypatch.setattr(T, "_send_module", lambda: types.SimpleNamespace())
    monkeypatch.setattr(T, "_owner_graph_clients", lambda task: [G()])
    st = _Store(_meta(draft_id="AAMkReal123"))
    _edit(T, st, {"body_html": EDITED + '<a href="javascript:alert(1)">x</a>'})
    (did, kw), = calls
    assert did == "AAMkReal123" and kw["body_is_html"] is True
    assert "<td>7</td>" in kw["body"] and "javascript" not in kw["body"]


def test_rich_edit_reaches_gmail_draft_as_html(monkeypatch):
    from neo.web.routes import tasks as T
    seen = {}
    monkeypatch.setattr(T, "_send_module", lambda: types.SimpleNamespace())
    monkeypatch.setattr(draft_send, "gmail_update_draft",
                        lambda meta, **kw: seen.update(kw) or {})
    st = _Store(_meta(draft_id="r-gmail-1", send_via="google_x"))
    _edit(T, st, {"body_html": EDITED})
    assert "<td>7</td>" in seen["html"] and "North | 7" in seen["body"]


def test_gmail_update_draft_writes_sanitized_html_part(monkeypatch):
    svc = _Gmail()
    monkeypatch.setattr(draft_send, "_gmail_client", lambda meta, slug: svc)
    monkeypatch.setattr(draft_send, "_gmail_fetch_draft", lambda s, d: {
        "text": "old", "headers": {"Subject": "S", "To": "riley@agency.test"},
        "attachments": [], "attachment_parts": []})
    draft_send.gmail_update_draft({"send_via": "google_x", "draft_id": "r1"},
                                  body="North | 7", html=EDITED + "<script>alert(1)</script>")
    (_k, kw), = svc.calls
    parts = _gmail_parts(kw["body"]["message"]["raw"])
    assert "<td>7</td>" in parts["text/html"] and "script" not in parts["text/html"]


def test_send_after_rich_edit_sends_the_edit(store, graph, provider):
    T, _pushed = provider
    st = _Store(_meta(draft_id="AAMkReal123"))
    _edit(T, st, {"body_html": EDITED})
    # The Send snapshot carries the same HTML: an echo, not a second edit.
    _edit(T, st, {"body_html": st.updated["body_html"], "body": st.updated["body"]})
    graph.calls.clear()
    draft_send._send_email_reply(dict(st.updated))
    html = _sent_html(graph, "update_draft")
    assert "<td>7</td>" in html and "<td>3</td>" not in html


def test_plain_edit_after_rich_edit_still_drops_html(provider):
    T, pushed = provider
    st = _Store(_meta(draft_id="AAMkReal123"))
    _edit(T, st, {"body_html": EDITED})
    _edit(T, st, {"body": "Plain words now."})
    assert "body_html" not in st.updated and st.updated["body"] == "Plain words now."


def test_send_snapshot_route_forwards_body_html():
    src = (Path(__file__).resolve().parents[1] / "routes" / "api.py").read_text()
    assert '"subject", "body", "body_html")' in src


def test_provider_push_resanitizes_at_the_boundary():
    from neo.web.routes import tasks as T
    out = T._sanitized_push_html({"body_html": '<td onclick="x()">7</td><script>a()</script>'})
    assert out and "onclick" not in out and "script" not in out
    assert T._sanitized_push_html({"body": "x"}) is None
