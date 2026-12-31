"""WYSIWYG draft-card guarantees.

Three regressions in how links survive a draft card:
  1. A stale cached SPA echoed its lossy tag-strip rendering of the draft
     (anchors -> bare labels, blank lines squashed) back through the draft
     PATCH, wiping every hyperlink before send. The server now recognizes
     that echo (`_is_linkstripped_echo`) and drops the body field.
  2. Markdown links whose URL carries literal parens (SharePoint folder
     paths like ".../Folder (draft)/...") were truncated at the first
     ')' by the markdown->HTML renderers.
  3. Bare URLs swallowed trailing sentence punctuation into the href.
"""
from __future__ import annotations

import sys
from pathlib import Path


from neo.domain.draft_send import _text_to_html  # noqa: E402
from neo.domain.ms_graph import plain_to_html  # noqa: E402
from neo.web.routes.tasks import _is_linkstripped_echo  # noqa: E402

RICH = (
    "Hi all - here are the links:\n\n"
    "[Doc A](https://x.sharepoint.com/Doc.aspx?sourcedoc=%7BAAA%7D)\n"
    "[Doc B](https://x.sharepoint.com/Doc.aspx?sourcedoc=%7BBBB%7D)\n\n"
    "Both docs are attached too.\n\n"
    "Neo"
)
# What the stale client's tag-strip produced: labels only (trailing space
# where the anchor was), single newlines everywhere.
DEGRADED = (
    "Hi all - here are the links:\n"
    "Doc A \n"
    "Doc B \n"
    "Both docs are attached too.\n"
    "Neo"
)


class TestLinkstrippedEcho:
    def test_degraded_echo_is_detected(self):
        assert _is_linkstripped_echo(DEGRADED, RICH) is True

    def test_real_wording_edit_passes(self):
        edited = DEGRADED.replace("Both docs", "All three docs")
        assert _is_linkstripped_echo(edited, RICH) is False

    def test_spacing_squash_with_links_intact_is_detected(self):
        # Second face of the same stale-client echo (second
        # sighting): every link survives but the tag-strip collapses the
        # paragraph gaps. Identical words + identical links + strictly fewer
        # blank lines = echo, not an edit.
        respaced = RICH.replace("\n\n", "\n")
        assert _is_linkstripped_echo(respaced, RICH) is True

    def test_adding_spacing_passes(self):
        airier = RICH.replace("attached too.\n\nEcho", "attached too.\n\n\n\nEcho")
        assert _is_linkstripped_echo(airier, RICH) is False

    def test_wording_edit_with_same_links_and_less_spacing_passes(self):
        # A human who rewrites a sentence AND tightens spacing changed the
        # words -> real edit, never dropped.
        edited = RICH.replace("\n\n", "\n").replace("Hi all", "Team")
        assert _is_linkstripped_echo(edited, RICH) is False

    def test_url_only_edit_passes(self):
        edited = RICH.replace("%7BBBB%7D", "%7BCCC%7D")
        assert _is_linkstripped_echo(edited, RICH) is False

    def test_identical_body_passes(self):
        assert _is_linkstripped_echo(RICH, RICH) is False

    def test_empty_old_body_passes(self):
        assert _is_linkstripped_echo(DEGRADED, "") is False

    def test_stray_space_before_punctuation_is_still_an_echo(self):
        # Third sighting: the tag-strip left a SPACE between the dead label and
        # the sentence period ("...the project folder ." instead of
        # "folder."). The old space-collapsing norm read that as a wording
        # change and let the echo through — whitespace must never disguise
        # a lossy echo as an edit.
        rich = (
            "Hi Riley - Alex asked me to send you the project materials: "
            "[the project folder](https://x.sharepoint.com/:f:/s/D/IgC5).\n\n"
            "It has the sample sheet.\n\n"
            "Thanks,\n\n"
            "Neo"
        )
        degraded = (
            "Hi Riley - Alex asked me to send you the project materials: "
            "the project folder .\n"
            "It has the sample sheet.\n"
            "Thanks,\n"
            "Neo"
        )
        assert _is_linkstripped_echo(degraded, rich) is True

    def test_spacing_squash_with_stray_spaces_is_still_an_echo(self):
        # Same stray-space tolerance for the links-intact/gaps-lost face.
        squashed = RICH.replace("\n\n", "\n").replace(
            "attached too.", "attached too ."
        )
        assert _is_linkstripped_echo(squashed, RICH) is True

    def test_deleting_one_link_and_its_line_is_a_real_edit(self):
        # Removing a whole line changes the words -> norms differ -> real edit.
        cut = RICH.replace(
            "[Doc B](https://x.sharepoint.com/Doc.aspx?sourcedoc=%7BBBB%7D)\n", ""
        )
        assert _is_linkstripped_echo(cut, RICH) is False


class TestMarkdownLinkRendering:
    URL_WITH_PARENS = (
        "https://x.sharepoint.com/Shared%20Documents/Projects/"
        "Acme%20-%20Folder%20(draft)"
    )

    def _check_full_href(self, render):
        html = render(f"See [the folder]({self.URL_WITH_PARENS}) today.")
        assert f'href="{self.URL_WITH_PARENS}"' in html
        assert ">the folder</a>" in html
        # No ')' garbage left dangling right after the anchor.
        assert "</a>)" not in html

    def test_ms_graph_renderer_keeps_paren_urls_whole(self):
        self._check_full_href(plain_to_html)

    def test_send_renderer_keeps_paren_urls_whole(self):
        self._check_full_href(_text_to_html)

    def test_plain_markdown_link_still_renders(self):
        html = _text_to_html("[docs](https://example.com/a/b)")
        assert '<a href="https://example.com/a/b">docs</a>' in html

    def test_bare_url_trailing_punctuation_stays_out_of_href(self):
        for render in (plain_to_html, _text_to_html):
            html = render("Check (https://example.com/page).")
            assert '<a href="https://example.com/page">' in html
            assert 'page)' not in html.split('href="', 1)[1].split('"', 1)[0]

    def test_newlines_become_breaks(self):
        assert "<br><br>" in _text_to_html("a\n\nb")


class TestAsEchoThreading:
    """A same-subject follow-up sent as Neo must REPLY into the existing
    thread even when that thread lives only in echo@'s Sent Items (
    #consecutive as-Neo mails each opened a brand-new thread because
    the fallback scanned only the inbox)."""

    class _FakeAppClient:
        def __init__(self):
            self.replied_to = None
            self.sent_fresh = None

        def list_inbox(self, *, top=25, since_iso=None):
            return []  # thread is NOT in the inbox — echo@ started it

        def list_sent(self, *, top=25):
            return [
                {"id": "SENT-1", "subject": "Acme project documents"},
                {"id": "SENT-0", "subject": "Unrelated"},
            ]

        def reply_all_to_message(self, mid, *, body_html, cc=None, to=None, attachments=None):
            self.replied_to = mid

        def send_mail(self, *, to, subject, body_html, cc=None, attachments=None):
            self.sent_fresh = {"to": to, "subject": subject}

    def _run(self, monkeypatch, subject):
        from neo.domain import draft_send
        from neo.domain import email_app

        fake = self._FakeAppClient()
        monkeypatch.setattr(email_app, "AppOnlyGraphClient", lambda: fake)
        monkeypatch.setattr(email_app, "echo_mailbox", lambda: "echo@example.com")
        draft_send._send_email_reply({
            "type": "email",
            "send_as": "echo",
            "subject": subject,
            "body": "Quick follow-up.",
            "to": ["ashby.example@assoc.example"],
        })
        return fake

    def test_same_subject_followup_replies_into_sent_thread(self, monkeypatch):
        fake = self._run(monkeypatch, "Re: Acme project documents")
        assert fake.replied_to == "SENT-1"
        assert fake.sent_fresh is None

    def test_new_subject_still_sends_fresh(self, monkeypatch):
        fake = self._run(monkeypatch, "Totally new topic")
        assert fake.replied_to is None
        assert fake.sent_fresh is not None


# ---------------------------------------------------------------------------
# Regression 4: a SECOND module-level
# `_html_to_text` added to neo/web/routes/api.py for the inbox feature shadowed
# the markdown-preserving one (last def wins at import). The draft card's
# ~5s live-sync poll then hydrated every card with the crude conversion:
# anchors stripped to bare labels, </p> collapsed to a single newline.
# The crude variant is now `_inbox_html_to_text`; this pins the shared name
# to the link-preserving behavior so a future duplicate can't shadow it again.
# ---------------------------------------------------------------------------

GRAPH_HTML = (
    "<html><body>"
    "<p>Hi Riley - Alex asked me to send "
    '<a href="https://contoso.sharepoint.com/:f:/s/X/IgAbc">the project folder</a>.</p>'
    "<p>It has the sample sheet.</p>"
    "<p>Thanks,</p><p>Neo</p>"
    "</body></html>"
)


def test_api_html_to_text_keeps_links_as_markdown():
    from neo.web.routes import api
    out = api._html_to_text(GRAPH_HTML)
    assert "[the project folder](https://contoso.sharepoint.com/:f:/s/X/IgAbc)" in out


def test_api_html_to_text_keeps_paragraph_blank_lines():
    from neo.web.routes import api
    out = api._html_to_text(GRAPH_HTML)
    assert "the project folder](https://contoso.sharepoint.com/:f:/s/X/IgAbc)." in out
    assert "\n\nIt has the sample sheet.\n\nThanks," in out


def test_inbox_variant_is_separately_named():
    from neo.web.routes import api
    assert api._inbox_html_to_text is not api._html_to_text
    # and the shared name really is the markdown-preserving one
    assert "[label](url)" in (api._html_to_text.__doc__ or "")
