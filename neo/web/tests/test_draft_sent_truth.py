"""A draft card must never claim SENT off a subject match alone.

When the backing Outlook draft id 404s, the status poll used to scan Sent for
any message whose normalized subject matched and call that proof of send. On
any thread the user also replies to directly, that always false-positives:
their own reply from a mail client carries the identical "RE: <subject>", so a card whose
body never left the Drafts folder would render SENT and persist that state.

The card's BODY is what distinguishes two replies on one conversation.
"""

from neo.web.routes.api import _body_fingerprint, _body_overlap

SUBJECT = "RE: Project Example - Quarterly planning details"

# What the card held and never sent.
CARD = """<p>1. Book both rooms, Willow on Monday and Juniper on Tuesday.
Most booking forms default to the largest room only, which would skip Willow.</p>
<p>2. Set the catering cutoff to Friday noon so it covers breakfast. A
standard 7 day or 3 meal window scopes that out.</p>
<p>Thanks,</p><p>Alex</p>"""

# What the user actually sent, same subject, entirely different content.
OTHER_SEND = """<p>That will be great if Robin can turn it around that quickly
by tomorrow morning. I think all the revisions are typos. There's no picnic in
the agenda or appendix, so we should just be able to strike those.</p>
<p>Two of the three posters are printed.</p><p>Thanks,</p><p>Alex</p>"""


def test_same_subject_different_body_is_not_a_send():
    """The exact false positive: identical subject, unrelated body."""
    assert _body_overlap(_body_fingerprint(CARD), OTHER_SEND) < 0.6


def test_verbatim_send_is_recognised():
    """Sending the card unchanged must still flip it to Sent."""
    assert _body_overlap(_body_fingerprint(CARD), CARD) >= 0.6


def test_lightly_edited_send_still_recognised():
    """Users edit in Superhuman before sending; that is the same message."""
    edited = CARD.replace("7 day or 3 meal", "seven day").replace(
        "<p>Thanks,</p>", "<p>Thanks so much,</p>")
    assert _body_overlap(_body_fingerprint(CARD), edited) >= 0.6


def test_quoted_trail_alone_does_not_prove_a_send():
    """Every reply on a thread quotes the same history. A candidate whose only
    resemblance is the quoted trail must not count as this card's send."""
    quoted = (
        "<p>Short new note.</p>"
        "<p>From: Alex Example</p>" + CARD
    )
    assert _body_overlap(_body_fingerprint(quoted), CARD) < 0.6


def test_empty_bodies_never_assert_a_send():
    assert _body_fingerprint("") == set()
    assert _body_overlap(set(), CARD) == 0.0
    assert _body_overlap(_body_fingerprint(CARD), "") == 0.0


def test_html_entities_and_tags_are_stripped():
    fp = _body_fingerprint("<div>Willow&nbsp;&amp; Juniper</div>")
    assert "willow" in fp and "juniper" in fp
    assert not any("<" in w or "&" in w for w in fp)
