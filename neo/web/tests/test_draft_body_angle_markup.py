"""Card bodies keep Slack angle-bracket markup instead of silently blanking it.

A card authored with ``<https://url|text>`` links was once
stored with every bullet empty, because _normalize_draft_body stripped any
``<...>`` as an HTML tag. Mutation check: restore the blanket ``<[^>]+>`` strip
and the link / mention tests fail.
"""
from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(ROOT))

from neo.web.routes.tasks import _normalize_draft_body as norm  # noqa: E402


def test_slack_link_becomes_markdown():
    out = norm("- GitHub: <https://github.com/example-user|github.com/example-user>")
    assert out == "- GitHub: [github.com/example-user](https://github.com/example-user)"


def test_bare_slack_url_keeps_url():
    assert norm("see <https://portfolio.example>") == "see https://portfolio.example"


def test_mentions_and_channel_refs_survive():
    body = "<@U0123ABC> and <#C99|general> <!here>"
    assert norm(body) == body


def test_prose_comparison_survives():
    assert norm("score a < 3 and b > 2") == "score a < 3 and b > 2"


def test_html_still_cleaned():
    body = '<p>Hi <b>Casey</b>,</p><p>See <a href="https://x.io/a">this</a><br>thanks</p>'
    assert norm(body) == "Hi Casey,\n\nSee [this](https://x.io/a)\nthanks"


def test_html_comment_stripped():
    assert norm("a<!-- note -->b") == "ab"
