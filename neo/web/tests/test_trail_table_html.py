"""The conversation trail above an email card keeps a sent TABLE as a table.

The failure: an email with a table was sent from a card whose own body_html
was right, yet
the "EMAIL - SENT" group still showed "#ItemStatusWaiting on..." with every
cell run together. The flattened copy was the TRAIL: a later card on the same
conversation (an auto-reply) renders the sent mail from Graph via
/drafts/{id}/thread, and that item carried plain text only.
"""
from __future__ import annotations

import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent.parent.parent
for p in (str(REPO_ROOT),):
    if p not in sys.path:
        sys.path.insert(0, p)

import neo.web.routes.api as api  # noqa: E402

TABLE = ("<p>Open items (22)</p><table><thead><tr><th>#</th><th>App</th></tr></thead>"
         "<tbody><tr><td>2</td><td onclick=\"x()\">Product1</td></tr></tbody></table>"
         "<script>alert(1)</script>")


def _graph(content, ctype="html"):
    return {"id": "m1", "body": {"contentType": ctype, "content": content},
            "from": {"emailAddress": {"name": "Owner", "address": "owner@example.org"}},
            "toRecipients": [], "ccRecipients": [], "sentDateTime": "2026-12-21T15:25:00Z",
            "subject": "Blockers", "bodyPreview": "Open items"}


def test_table_mail_trail_item_carries_sanitized_table_html():
    item = api._graph_msg_to_thread_item(_graph(TABLE), [])
    html = item.get("body_html") or ""
    assert "<table" in html and "<td>Product1</td>" in html
    assert "script" not in html and "onclick" not in html
    assert item["body"], "plain body stays as the fallback"


def test_prose_mail_has_no_rich_body():
    item = api._graph_msg_to_thread_item(_graph("<p>Thanks, Owner</p>"), [])
    assert "body_html" not in item


def test_plain_text_mail_has_no_rich_body():
    item = api._graph_msg_to_thread_item(_graph("<table>not html</table>", "text"), [])
    assert "body_html" not in item
