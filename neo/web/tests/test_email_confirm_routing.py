"""A confirm goes to the REQUESTER, and the body is the reply.

A confirm could go to the wrong person, and a draft could open with Neo's own
narration. Two independent defects:

  * the private confirmation was sent with Graph's bare ``/reply``, which
    addresses the SENDER of the message being replied to — so on a thread with
    several participants it goes to whoever spoke last, not to whoever asked.
    The identity layer resolves the requester; this path must use it.
  * the email body came from ``final_text`` — every assistant text block
    joined — while the channel's own prompt promises "your final assistant
    message will be sent as the reply body itself". Joined text would
    open a draft with "I'll dig into the thread…", addressed to everyone.
"""
from __future__ import annotations

import sys
from pathlib import Path

_REPO = Path(__file__).resolve().parents[3]
# Relative to THIS file, never the deployed tree: the promotion gate runs the
# suite in a detached worktree, and a hardcoded path imported the DEPLOYED
# email_channel there — so the candidate's tests measured the old code
# (two ownership tests failed on prod, passed everywhere else).
sys.path.insert(0, str(_REPO))

from neo.channels import email_channel as ec       # noqa: E402
from neo.core import runner as rn             # noqa: E402
from neo.core.stream_drain import TurnAccumulator  # noqa: E402


class _Graph:
    """Records what would have been sent, and how."""

    def __init__(self):
        self.reply_all = []
        self.reply = []

    def reply_all_to_message(self, mid, *, body_html, cc=None, to=None, attachments=None):
        self.reply_all.append({"mid": mid, "to": to, "cc": cc, "html": body_html})

    def reply_to_message(self, mid, *, body_html):
        self.reply.append({"mid": mid, "html": body_html})


class _Ctx:
    message_id = "AAMk-inbound"
    conversation_id = "conv-1"
    subject = "Fw: Acme - Project agenda"
    from_addr = "alex@example.com"     # Alex spoke last on the thread
    body = "…"


def test_confirm_addresses_the_requester_not_the_last_speaker():
    g = _Graph()
    ec._send_group_confirm_email(_Ctx(), graph=g, draft_body="Emery,\n\nThe agenda…",
                                 task_number=12,
                                 requester_email="emery@example.com")
    assert not g.reply, "bare /reply addresses the last speaker — that was the bug"
    assert len(g.reply_all) == 1
    sent = g.reply_all[0]
    assert sent["to"] == ["emery@example.com"], "the requester owns the request"
    assert sent["mid"] == "AAMk-inbound", "still anchored -> stays in the thread"


def test_the_confirm_never_cc_s_the_group():
    """It carries an UNCONFIRMED draft; the client thread must not see it.
    Narrowing `to` also clears Graph's auto-populated cc (email_app)."""
    g = _Graph()
    ec._send_group_confirm_email(_Ctx(), graph=g, draft_body="body",
                                 task_number=12,
                                 requester_email="emery@example.com")
    assert not (g.reply_all[0]["cc"] or []), "no cc — not even the owner"


def test_no_resolved_requester_falls_back_rather_than_guessing():
    g = _Graph()
    ec._send_group_confirm_email(_Ctx(), graph=g, draft_body="b",
                                 task_number=1, requester_email="")
    assert len(g.reply) == 1 and not g.reply_all


# --- the body ------------------------------------------------------------------

def test_final_block_is_the_last_block_not_the_transcript():
    acc = TurnAccumulator()
    acc.add_text("I'll dig into the thread and what we actually have on file.")
    acc.add_text("Task 12 is the prior thread. Let me read it.")
    acc.add_text("Emery,\n\nOne more pass, this time on the attachment itself.\n\n"
                 "Best,\n\nAlex")
    r = rn.RunResult()
    r.stream_acc = acc
    r.final_text = acc.finalize("")
    r.final_block = (acc.last_text or "").strip()

    assert r.final_block.startswith("Emery,")
    assert "Let me read it" not in r.final_block
    assert "Let me read it" in r.final_text, (
        "chat still gets everything — joining is right for the transcript"
    )


def test_runner_exposes_final_block_on_both_drain_paths():
    src = (_REPO / "neo" / "core" / "runner.py").read_text()
    assert src.count("result.final_block") >= 4, (
        "the CLI drain and the SDK drain must both set it"
    )
    assert "final_block: str" in src


def test_the_email_channel_prefers_the_final_block():
    src = (_REPO / "neo" / "channels" / "email_channel.py").read_text()
    body = src[src.index("# THE EMAIL BODY IS THE FINAL BLOCK"):]
    body = body[:body.index("reply_text = _strip_turn_meta")]
    assert 'getattr(result, "final_block"' in body
    assert "reply_text = _final_block or _full" in body


def test_a_tiny_final_block_falls_back_to_the_full_text():
    """A turn ending on "Done." must not become a one-word email: extra prose
    in front is reviewable, a truncated body silently is not."""
    src = (_REPO / "neo" / "channels" / "email_channel.py").read_text()
    body = src[src.index("# THE EMAIL BODY IS THE FINAL BLOCK"):]
    body = body[:body.index("reply_text = _strip_turn_meta")]
    assert "len(_final_block) < 80" in body
    assert "reply_text = _full" in body
