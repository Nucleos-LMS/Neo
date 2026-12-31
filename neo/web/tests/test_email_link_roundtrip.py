"""Email card links reach the recipient as real <a href> anchors.

Avery: an Outlook @mention (<a href="mailto:neo@org7.example">@Neo</a>)
mirrored into the card as "[@Neo](mailto:neo@org7.example)" and the next save
wrote that LITERAL markdown into the Outlook draft. The text -> HTML renderers
only linked https?:// — so every leg that turns the card's plain body into
HTML (card PATCH -> ms_graph.update_draft, Send -> draft_send._text_to_html,
Slack mrkdwn) now links a validated mailto: too. javascript: never.

No real mail: Graph is a fake.
"""
from __future__ import annotations

import sys
from neo.web.tests._modswap import modswap as _modswap  # noqa: E402
import types
from pathlib import Path

import pytest

_ROOT = Path(__file__).resolve().parents[1]          # neo/
sys.path.insert(0, str(_ROOT.parent))                 # repo root

from neo.domain import draft_send, ms_graph  # noqa: E402

BODY = ("Agreed.\n\n[@Neo](mailto:neo@org7.example), ask Casey. "
        "See [the doc](https://x.test/doc).")
MAILTO_A = '<a href="mailto:neo@org7.example">@Neo</a>'
HTTPS_A = '<a href="https://x.test/doc">the doc</a>'
EVIL = "[x](javascript:alert(1)) [y](mailto:javascript:alert(1)) [z](mailto:nobody)"


@pytest.mark.parametrize("render", [ms_graph.plain_to_html, draft_send._text_to_html],
                         ids=["neo.domain.ms_graph.plain_to_html", "draft_send._text_to_html"])
def test_markdown_links_render_as_anchors(render):
    html = render(BODY)
    assert MAILTO_A in html and HTTPS_A in html
    assert "](" not in html, html


@pytest.mark.parametrize("render", [ms_graph.plain_to_html, draft_send._text_to_html],
                         ids=["neo.domain.ms_graph.plain_to_html", "draft_send._text_to_html"])
def test_unsafe_or_malformed_targets_are_never_linked(render):
    assert "<a" not in render(EVIL)


def test_card_patch_body_lands_in_outlook_as_anchors():
    # The card PATCH hands ms_graph.update_draft the plain body; _prep_body is
    # what turns it into the HTML Outlook stores.
    html = ms_graph._prep_body(BODY, "HTML", False)
    assert MAILTO_A in html and HTTPS_A in html


class _FakeGraph:
    calls: list = []

    def __init__(self, *_a, **_kw):
        pass

    def update_draft(self, did, **kw):
        _FakeGraph.calls.append(("update_draft", did, kw))
        _FakeGraph.to = kw.get("to") or []
        return {}

    def _graph_call(self, method, path, **_kw):
        """The send reads the draft back before it goes out: no files, the card's people."""
        assert method == "GET"
        if "/attachments" in path:
            return {"value": []}
        return {"isDraft": True, "toRecipients": [{"emailAddress": {"address": a}} for a in _FakeGraph.to]}

    def send_draft(self, did):
        _FakeGraph.calls.append(("send_draft", did, {}))


def test_send_in_place_outlook_draft_carries_anchors(tmp_path, monkeypatch):
    monkeypatch.setenv("NEO_STATE_DB", str(tmp_path / "state.db"))
    _FakeGraph.calls = []
    _modswap(monkeypatch, "ms_graph", types.SimpleNamespace(GraphClient=_FakeGraph))
    monkeypatch.setattr(draft_send, "_delegated_token_path", lambda meta: None)
    draft_send._send_email_reply({
        "type": "email", "send_as": "user", "to": ["ashby@agency.test"],
        "subject": "Re: plan", "body": BODY, "draft_id": "AAMkReal123",
        "_sender_email": "alex@example.com",
    })
    kind, _did, kw = _FakeGraph.calls[0]
    assert kind == "update_draft"
    assert MAILTO_A in kw["body"] and HTTPS_A in kw["body"]
    assert "](mailto:" not in kw["body"]


def test_slack_mrkdwn_links_mailto():
    out = draft_send._markdown_to_mrkdwn(BODY)
    assert "<mailto:neo@org7.example|@Neo>" in out and "<https://x.test/doc|the doc>" in out
    assert "<javascript" not in draft_send._markdown_to_mrkdwn(EVIL)
