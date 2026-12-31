"""GROUP-REPLY CONFIRM FLOW tests (neo/channels/email_channel.py).

On a GROUP email thread Neo must not (a) anchor
its reply-all on the requester's private follow-up, so "everyone" hears nothing,
or (b) leak internal narration into email bodies. The behavior:

  - 1:1 thread (requester + echo only) -> instant auto-send, unchanged.
  - GROUP thread + "share" verdict -> NO auto reply-all. The requester gets a
    PRIVATE confirm reply carrying the proposed text + a web-task link, and an
    editable reply-all card is parked in their web task with a
    group_anchor_message_id (the group-bearing message to anchor the send on).
  - The requester's short affirmative email ("send it") fires the PARKED body
    as a reply-all anchored on the STORED group anchor — never a fresh answer.
  - Non-plain affirmatives ("send it to Member_f only", "yes but change the date")
    route to the brain as normal turns.
  - Email bodies carry ONLY the final composed reply: leading internal
    narration paragraphs are stripped (stream_drain.strip_leading_narration).
"""
from __future__ import annotations

import json
import sys
from dataclasses import dataclass
from pathlib import Path

import pytest


from neo.channels import email_channel as EC  # noqa: E402
from neo.core.stream_drain import strip_leading_narration  # noqa: E402


# ---- fakes (mirroring test_email_channel.py) -------------------------------

class FakeGraph:
    """Records by WHO RECEIVES IT, not by which Graph verb was used.

    A replyAll with a narrowed ``to`` is a PRIVATE reply wearing replyAll's
    clothes: the recipient set is rewritten to those addresses (and the
    auto-populated cc cleared), which is how the confirm mail reaches only the
    requester while staying in the thread. So ``reply_alls`` means "the group
    received this" — the leak surface every test here guards — and ``replies``
    means "one person did".
    """

    def __init__(self):
        self.replies: list[tuple[str, str, list]] = []   # private (sender or narrowed)
        self.reply_alls: list[tuple[str, str]] = []      # the WHOLE thread
        self.sent: list[dict] = []

    def reply_to_message(self, message_id, *, body_html):
        self.replies.append((message_id, body_html, []))

    def conversation_participants(self, conversation_id, *, exclude=None, top=50):
        # The un-narrowed send unions in everyone echo@ has seen on the
        # conversation; these tests assert recipients elsewhere, so an empty
        # roster keeps them about what they test.
        return []

    def reply_all_to_message(self, message_id, *, body_html, cc=None, to=None, attachments=None):
        if to:
            self.replies.append((message_id, body_html, list(to)))
            return
        self.reply_alls.append((message_id, body_html))

    def send_mail(self, *, to, subject, body_html, cc=None, attachments=None):
        self.sent.append({"to": to, "subject": subject, "body": body_html})


@dataclass
class FakeResult:
    final_text: str = ""
    session_id: str = "sess-1"
    error: str | None = None


class CountingBrain:
    """A brain stub that counts invocations — proves 'send it' never composes."""

    def __init__(self, text="Here's the summary everyone asked for. Best,\n\nOwner"):
        self.calls = 0
        self.text = text

    def __call__(self, **kwargs):
        self.calls += 1
        return FakeResult(final_text=self.text)


def _forbidden_brain(**kwargs):
    raise AssertionError("brain must not run for a plain send confirmation")


def _msg(*, mid="g1", conv="conv-A", subject="Project doc index",
         body="hi", frm="bob@example.com", to=None, cc=None, is_draft=False):
    return {
        "id": mid,
        "conversationId": conv,
        "internetMessageId": f"<{mid}@x>",
        "subject": subject,
        "body": {"contentType": "text", "content": body},
        "from": {"emailAddress": {"address": frm}},
        "internetMessageHeaders": [{"name": "X-MS-Exchange-Organization-AuthAs", "value": "Internal"}],
        "toRecipients": [{"emailAddress": {"address": a}} for a in (to or [])],
        "ccRecipients": [{"emailAddress": {"address": a}} for a in (cc or [])],
        "isDraft": is_draft,
    }


GROUP_TO = ["echo@example.com", "member_f@agency.example"]
GROUP_CC = ["member_g@agency.example", "ashby@agency.example"]
ECHO = {"echo@example.com"}


@pytest.fixture(autouse=True)
def _env(monkeypatch, tmp_path):
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    monkeypatch.setenv("ECHO_EMAIL_ADDRESSES", "echo@example.com")
    monkeypatch.setenv("NEO_CREDS_DIR", str(tmp_path / "creds"))
    monkeypatch.setattr(EC, "WORKSPACE_BASE", tmp_path / "ws")
    # Deterministic verdict: these tests exercise routing, not the classifier.
    monkeypatch.setattr(EC.sensitivity, "classify",
                        lambda req, rep, *, requester_is_owner, requester, store=None: "share")


@pytest.fixture
def store(tmp_path):
    from neo.core.storage import Store
    s = Store(tmp_path / "state.db")
    # The requester is a KNOWN member. Without this, first-touch onboarding
    # intercepts every org-domain sender ahead of the confirm flow and these
    # tests exercise the welcome mail instead of the thing they are about.
    for who in ("bob@example.com", "member_a@example.com"):
        s.add_invited_user(who, role="member")
    return s


def _parked_group_draft(store, conv="conv-A"):
    """(task_number, draft_row, meta) for the parked group reply, via the same
    lookup production uses."""
    return EC._find_pending_group_reply(store, conv)


def _park_group_reply(store, graph=None, brain=None):
    """Drive the inbound GROUP message through process_message; returns
    (result, graph)."""
    g = graph or FakeGraph()
    msg = _msg(body="Neo, can you send everyone the doc index link?",
               to=GROUP_TO, cc=GROUP_CC)
    res = EC.process_message(
        msg, graph=g, store=store,
        run_brain=brain or CountingBrain(), echo_addrs=ECHO, slack=object(),
    )
    return res, g


# ---- group detection + hold --------------------------------------------------


def test_group_thread_holds_private_confirm_and_parks_anchor(store):
    res, g = _park_group_reply(store)
    assert res.action == "held"
    # NO reply-all fired; exactly one PRIVATE reply to the requester.
    assert g.reply_alls == []
    assert len(g.replies) == 1
    mid, html, _to = g.replies[0]
    assert mid == "g1"                       # /reply on the inbound message
    assert "doc index" not in mid
    # The confirm carries the proposed text + the one-line instruction + link.
    assert "send it" in html
    assert "whole thread" in html
    assert "/app/tasks/" in html
    assert "Here&#x27;s the summary everyone asked for" in html

    # Draft parked with the GROUP-BEARING anchor + the confirm requester.
    tn, row, meta = _parked_group_draft(store)
    assert meta["group_anchor_message_id"] == "g1"
    assert meta["group_confirm_requester"] == "bob@example.com"
    assert meta["type"] == "email_reply"
    assert not meta.get("sent")
    # The reply-all recipient list excludes echo@, includes the group.
    assert "member_f@agency.example" in meta["to"]
    assert "member_g@agency.example" in meta["to"]
    assert "echo@example.com" not in meta["to"]


def test_one_to_one_thread_still_auto_sends_instantly(store):
    # from + to(echo only): participant set minus echo minus requester is empty.
    g = FakeGraph()
    msg = _msg(mid="s1", conv="conv-1to1",
               body="Neo, can you pull the Q3 revenue summary?",
               to=["echo@example.com"])
    res = EC.process_message(msg, graph=g, store=store,
                             run_brain=CountingBrain(), echo_addrs=ECHO,
                             slack=object())
    assert res.action == "sent"
    assert len(g.reply_alls) == 1 and g.reply_alls[0][0] == "s1"
    assert g.replies == []


# ---- emailed "send it" confirmation -----------------------------------------


def test_send_it_fires_reply_all_on_group_anchor(store):
    _park_group_reply(store)
    g2 = FakeGraph()
    follow = _msg(mid="p2", conv="conv-A", body="Send it",
                  to=["echo@example.com"])
    res = EC.process_message(follow, graph=g2, store=store,
                             run_brain=_forbidden_brain, echo_addrs=ECHO,
                             slack=object())
    assert res.action == "sent"
    # Fired ONCE, as reply-all, anchored on the GROUP message — not "p2".
    assert len(g2.reply_alls) == 1
    anchor, html = g2.reply_alls[0]
    assert anchor == "g1"
    # ...and it sent the PARKED body, not a fresh composition.
    assert "Here&#x27;s the summary everyone asked for" in html
    assert g2.replies == []
    # The draft is consumed: no pending group reply remains.
    assert _parked_group_draft(store) is None
    tn = res.reason.split("#")[-1]
    row_meta = None
    for m in store.list_vulcan_messages(int(tn)):
        if m.get("kind") == "draft":
            row_meta = json.loads(m["draft_meta_json"])
    assert row_meta and row_meta.get("sent") is True


def test_send_it_uses_web_edited_body(store):
    # Edits made on the web card between confirm and "send it" must win.
    _park_group_reply(store)
    tn, row, meta = _parked_group_draft(store)
    meta["body"] = "EDITED: final version of the doc index note."
    store.update_vulcan_draft(tn, meta["draft_id"],
                              draft_meta_json=json.dumps(meta))
    g2 = FakeGraph()
    follow = _msg(mid="p3", conv="conv-A", body="yes, send it please",
                  to=["echo@example.com"])
    res = EC.process_message(follow, graph=g2, store=store,
                             run_brain=_forbidden_brain, echo_addrs=ECHO,
                             slack=object())
    assert res.action == "sent"
    assert "EDITED: final version" in g2.reply_alls[0][1]
    assert g2.reply_alls[0][0] == "g1"


def test_send_it_from_wrong_sender_does_not_fire(store):
    # An external sender is stopped by the domain gate; an INTERNAL teammate
    # who isn't the confirm requester must fail the requester-match guard.
    # Neither ever fires the parked group send.
    _park_group_reply(store)
    for frm in ("member_f@agency.example", "member_a@example.com"):
        g2 = FakeGraph()
        follow = _msg(mid=f"p4-{frm.split('@')[0]}", conv="conv-A",
                      body="send it", frm=frm, to=["echo@example.com"])
        res = EC.process_message(follow, graph=g2, store=store,
                                 run_brain=CountingBrain(), echo_addrs=ECHO,
                                 slack=object())
        assert g2.reply_alls == []
        assert "group reply confirmed" not in res.reason
    # Bob's original parked draft is still the pending one, untouched.
    tn, row, meta = _parked_group_draft(store)
    assert not meta.get("sent")


def test_group_addressed_yes_does_not_fire(store):
    # The requester says "yes" ON the group thread (answering a human, with
    # the group in To/Cc) — that is not a private confirmation to Neo.
    _park_group_reply(store)
    g2 = FakeGraph()
    follow = _msg(mid="p5", conv="conv-A", body="yes",
                  to=["member_f@agency.example", "echo@example.com"], cc=GROUP_CC)
    EC.process_message(follow, graph=g2, store=store,
                       run_brain=CountingBrain(), echo_addrs=ECHO,
                       slack=object())
    assert g2.reply_alls == []
    # Draft still parked, untouched.
    assert _parked_group_draft(store) is not None


def test_revision_follow_up_routes_to_brain_and_keeps_group_anchor(store):
    # "yes but change the date" is NOT a plain confirmation: the brain runs a
    # normal turn, and the revised draft re-parks on a GROUP thread (detected
    # via the prior parked draft) with the ORIGINAL group anchor — a private
    # follow-up must never be mistaken for a 1:1 thread.
    _park_group_reply(store)
    brain = CountingBrain(text="Revised: the index now shows the new date.")
    g2 = FakeGraph()
    follow = _msg(mid="p6", conv="conv-A", body="yes but change the date",
                  to=["echo@example.com"])
    res = EC.process_message(follow, graph=g2, store=store, run_brain=brain,
                             echo_addrs=ECHO, slack=object())
    assert brain.calls == 1
    assert res.action == "held"
    assert g2.reply_alls == []            # still nothing to the group
    assert len(g2.replies) == 1           # fresh private confirm
    tn, row, meta = _parked_group_draft(store)
    assert meta["group_anchor_message_id"] == "g1"   # NOT "p6"
    assert "Revised: the index" in meta["body"]


# ---- affirmative classifier ---------------------------------------------------


@pytest.mark.parametrize("body", [
    "send it",
    "Send it!",
    "SEND",
    "yes",
    "Yep",
    "go ahead",
    "go ahead and send it",
    "ok send it",
    "yes, send it please",
    "ship it",
    "approved",
    "Send it\n\nBest,\nOwner",                              # signature stripped
    "send it\n\n> On Aug 12, Neo <echo@example.com> wrote:\n> Here's the reply…",
    "Send it.\nOn Wed, Aug 12, 2026 Neo wrote:\nproposed reply text",
])
def test_confirmation_positives(body):
    assert EC.is_send_confirmation(body) is True


@pytest.mark.parametrize("body", [
    "send it to Member_f only",
    "don't send",
    "do not send it",
    "no",
    "not yet",
    "yes but change the date",
    "hold off",
    "wait",
    "send it after you fix the date",
    "can you resend the summary",
    "what does it say",
    "sounds good",                                          # no consent core
    "yes please go ahead and send it now thanks",           # > 6 words
    "",
    "> send it",                                            # quoted only
])
def test_confirmation_negatives(body):
    assert EC.is_send_confirmation(body) is False


# ---- body hygiene: leading-narration stripping --------------------------------


def test_strips_third_person_monologue_head():
    text = ("The user is asking me (in front of the group) to re-send the "
            "doc-index message.\n\nHi all, here is the doc index link: "
            "https://example.com/idx")
    assert strip_leading_narration(text) == (
        "Hi all, here is the doc index link: https://example.com/idx")


def test_strips_stacked_narration_head():
    text = ("The user wants the doc-index message re-sent to the thread.\n\n"
            "Let me quickly verify the task exists.\n\n"
            "Verified: task #12 exists and the link is current.\n\n"
            "Hi team, resending the doc index below. Best,\n\nOwner")
    out = strip_leading_narration(text)
    assert out.startswith("Hi team, resending")
    assert "Verified:" not in out
    assert "The user wants" not in out


def test_normal_greeting_reply_passes_untouched():
    text = "Hi Member_f,\n\nHere is the updated doc index.\n\nBest,\n\nOwner"
    assert strip_leading_narration(text) == text


def test_answer_first_reply_passes_untouched():
    text = ("Thanks for flagging this. The Q3 numbers are attached.\n\n"
            "Best,\n\nOwner")
    assert strip_leading_narration(text) == text


def test_sole_first_person_commitment_is_not_eaten():
    # "I'll check…" as the WHOLE reply is a genuine answer, not narration.
    text = "I'll check with Member_e and get back to you tomorrow."
    assert strip_leading_narration(text) == text


def test_all_monologue_reply_is_skipped_not_emailed(store):
    g = FakeGraph()
    brain = CountingBrain(
        text=("The user is asking me to re-send the doc index.\n\n"
              "The user wants this to reach the whole group."))
    msg = _msg(mid="n1", conv="conv-N", body="Neo, resend the index",
               to=["echo@example.com"])
    res = EC.process_message(msg, graph=g, store=store, run_brain=brain,
                             echo_addrs=ECHO, slack=object())
    assert res.action == "skipped"
    # The monologue itself never goes out. The requester alone gets a short "I came back with nothing" note
    # instead of silence — never the narration, never anyone else.
    assert g.reply_alls == [] and g.sent == []
    assert len(g.replies) == 1
    for _mid, body, to in g.replies:
        assert "The user is asking" not in body and "whole group" not in body
        assert to == ["bob@example.com"]


def test_auto_send_body_carries_only_the_composed_reply(store):
    g = FakeGraph()
    brain = CountingBrain(
        text=("The user wants the Q3 numbers sent over. Let me quickly verify "
              "the task exists.\n\n"
              "Here are the Q3 numbers: revenue was up 12%. Best,\n\nOwner"))
    msg = _msg(mid="h1", conv="conv-H", body="Neo, send me the Q3 numbers",
               to=["echo@example.com"])
    res = EC.process_message(msg, graph=g, store=store, run_brain=brain,
                             echo_addrs=ECHO, slack=object())
    assert res.action == "sent"
    body = g.reply_alls[0][1]
    assert "Q3 numbers: revenue was up 12%" in body
    assert "The user wants" not in body
    assert "quickly verify" not in body


# ---- draft_send anchors on the group-bearing message id -----------------------


def test_web_send_path_anchors_on_group_anchor(monkeypatch):
    from neo.domain import draft_send
    from neo.domain import email_app

    calls = {"reply_alls": []}

    class FakeAppGraph:
        def reply_all_to_message(self, message_id, *, body_html, cc=None, to=None, attachments=None):
            calls["reply_alls"].append((message_id, body_html, cc))

        def conversation_participants(self, conversation_id, *, exclude=None, top=50):
            return []

        def send_mail(self, **kwargs):
            raise AssertionError("must reply in-thread, not compose fresh")

    monkeypatch.setattr(email_app, "AppOnlyGraphClient", FakeAppGraph)
    monkeypatch.setattr(email_app, "echo_mailbox", lambda: "echo@example.com")

    meta = {
        "type": "email_reply", "send_as": "echo",
        "draft_id": "emailreply-g1-abc",             # synthetic — compose path
        "to": ["member_f@agency.example"], "cc": [], "bcc": [],
        "subject": "Re: Project doc index",
        "body": "Here is the doc index.",
        "reply_message_id": "p2-private-followup",   # newest (private) message
        "group_anchor_message_id": "g1-group-msg",   # group-bearing anchor
        "conversation_id": "conv-A", "reply_mode": "reply_all",
    }
    draft_send._send_email_reply(meta)
    assert len(calls["reply_alls"]) == 1
    assert calls["reply_alls"][0][0] == "g1-group-msg"   # NOT the private id


# --- confirming from a PHONE ---------------------------------------------------
#
# A mobile client appends "Sent from my iPhone". If that line survives
# stripping, the classifier sees "send it sent from my iphone" — over the
# allow-list, so not a confirmation — and the message routes to the brain as a
# fresh request, which re-composes the reply and parks another draft instead of
# sending the first one.
#
# Enumerating known signatures is a losing game: a sign-off can say anything.
# The rule is: classify the FIRST PARAGRAPH only. Everything
# after the first blank line is somebody's sign-off and it does not matter
# what it says. The pattern list survives only as a fallback for clients that
# append a signature with no blank line before it.

@pytest.mark.parametrize("sig", [
    # signatures nobody enumerated, and nobody has to
    "Alex Example\nCEO, Exampleco\n(555) 555-0101",
    "-- \nN",
    "This email and any attachments are confidential and may be legally "
    "privileged. If you are not the intended recipient, delete it.",
    '"The only way out is through" - anon',
    "Best,\nOwner",
    "\u2014 sent from a train",
    "Exampleco, Inc. | 123 Market St | Do not print this email",
    # and the mobile ones the first attempt hardcoded
    "Sent from my iPhone",
    "Get Outlook for iOS",
    "Sent from Superhuman",
])
def test_a_confirmation_survives_ANY_signature(sig):
    assert EC.is_send_confirmation(f"send it\n\n{sig}") is True, sig
    assert EC.is_send_confirmation(f"Send it\n\n{sig}") is True, sig


def test_a_signature_with_no_blank_line_before_it_still_works():
    """Rule 1 (first paragraph) cannot separate these, which is the only
    reason the pattern list still exists."""
    assert EC.is_send_confirmation("send it\nSent from my iPhone") is True


def test_an_affirmative_spanning_two_lines_is_not_cut_in_half():
    """The paragraph rule must not truncate the consent itself."""
    assert EC.is_send_confirmation("sounds good\nsend it\n\nOwner") is True


def test_the_general_rule_is_the_primary_one():
    """Guard against someone 'simplifying' this back into an enumeration of
    signatures, which is what it was and what did not work."""
    import inspect
    src = inspect.getsource(EC._strip_reply_chrome)
    assert "FIRST PARAGRAPH ONLY" in src
    assert "losing game" in src, (
        "the reasoning must stay next to the code, or the next person "
        "re-adds a signature list"
    )


@pytest.mark.parametrize("body", [
    "don't send it",
    "send it to Member_f only",
    "yes but change the date first",
    "hold off, don't send",
    "send it after Thursday",
])
def test_a_signature_does_not_make_a_non_confirmation_fire(body):
    """The loop fix must not widen what counts as consent. Anything with a
    negation, a condition or an edit still routes to the brain — firing a
    parked reply-all on one of these is the failure mode the confirm flow
    exists to prevent."""
    assert EC.is_send_confirmation(f"{body}\n\nSent from my iPhone") is False


def test_a_signature_alone_is_not_a_confirmation():
    """Stripping chrome must not turn an empty body into consent."""
    assert EC.is_send_confirmation("Sent from my iPhone") is False
    assert EC.is_send_confirmation("\n\nGet Outlook for iOS\n") is False


# --- a plain yes said in plain words --------------------------------------------
#
# "Like it\nSend please" must fire the parked group reply-all on the
# deterministic path. A bare, unconditional yes should never need the brain.

@pytest.mark.parametrize("body", [
    "Like it\nSend please",
    "Like it. Send please.",
    "love it, send it",
    "nice, send away",
    "works, send it",
    "looks right, send it",
    "correct, send it",
    "fine, send it",
])
def test_a_plain_yes_in_plain_words_is_a_confirmation(body):
    assert EC.is_send_confirmation(body) is True, body


@pytest.mark.parametrize("body", [
    "like it but change the subject",
    "love it, don't send yet",
    "looks right, send it after the call",
    "nice, send it to Member_f only",
    "correct the second paragraph and send",
])
def test_approval_adjectives_do_not_widen_consent(body):
    """The adjectives are adjectives. A negation, a condition or an edit still
    routes to the brain — widening the allow-list must not widen what counts
    as an unconditional yes."""
    assert EC.is_send_confirmation(body) is False, body


# --- qualified replies must be HANDLED, not refused ---------
#
# "what about all these conditionals, send to one person, send but change, send
# at this time, etc, where did all the intelligence go? This just gets a
# refusal."
#
# is_send_confirmation() only answers "is this a plain unconditional yes". A
# qualified reply correctly returns False and routes to the brain — but the
# prompt never mentioned that a reply was already PARKED, so the brain had no
# idea and composed a fresh one, parking a SECOND draft and mailing it again.
# Every qualified instruction produced another copy of the draft instead of the
# edit that was asked for. The classifier was never where that intelligence
# belonged; the brain just needed the draft in hand.

class _ParkedStore:
    def __init__(self, body="Here is the rundown...", to=None, cc=None):
        self._body, self._to, self._cc = body, to or ["riley@example.com"], cc or []

    def get_task_by_thread_ts(self, key):
        return {"task_number": 12}

    def list_vulcan_messages(self, tn):
        import json as _j
        return [{"kind": "draft", "draft_meta_json": _j.dumps({
            "type": "email_reply", "group_anchor_message_id": "ANCHOR",
            "to": self._to, "cc": self._cc, "body": self._body})}]


def _ctx(body, subject="Re: grants"):
    return EC.EmailContext(
        message_id="m1", internet_message_id="<m1>", conversation_id="c1",
        from_addr="alex@example.com", to_addrs=["echo@example.com"],
        cc_addrs=[], subject=subject, body=body, is_draft=False)


@pytest.mark.parametrize("instruction", [
    "send it to Member_f only",
    "send but change the date to Thursday",
    "send it at 4pm",
    "yes but drop the second paragraph",
    "looks good, just fix Riley's address",
])
def test_a_qualified_reply_puts_the_parked_draft_in_front_of_the_brain(instruction):
    prompt = EC._build_prompt(_ctx(instruction), "alex@example.com",
                              store=_ParkedStore())
    assert "A REPLY IS ALREADY PARKED" in prompt
    assert "Here is the rundown" in prompt, "the actual draft text must be there"
    assert "riley@example.com" in prompt, "and who it currently goes to"
    assert "not a new request" in prompt
    assert "Do NOT start from scratch" in prompt, (
        "composing fresh is what produced a second parked draft"
    )


def test_the_instruction_covers_the_cases_owner_named():
    """Recipients, wording, and timing — each needs different handling, and a
    generic 'edit it' would leave the timing case sending immediately."""
    prompt = EC._build_prompt(_ctx("send it at 4pm"), "alex@example.com",
                              store=_ParkedStore())
    block = prompt.split("INSTRUCTION ABOUT THIS")[1]
    assert "narrowed the recipients" in block
    assert "send LATER" in block
    assert "ask ONE short question" in block, (
        "an unclear instruction must ask, not re-park the same text"
    )


def test_a_thread_with_no_parked_draft_keeps_the_prompt_unchanged():
    """A brand-new email must not gain a phantom draft section."""
    for store in (None, _ParkedStore(body="")):
        prompt = EC._build_prompt(_ctx("what is up", "New"), "alex@example.com",
                                  store=store)
        assert "A REPLY IS ALREADY PARKED" not in prompt


def test_prompt_building_survives_a_broken_store():
    """Prompt composition must never be taken down by the draft lookup."""
    class _Boom:
        def get_task_by_thread_ts(self, key):
            raise RuntimeError("db gone")

    prompt = EC._build_prompt(_ctx("send it to Member_f only"), "alex@example.com",
                              store=_Boom())
    assert prompt and "A REPLY IS ALREADY PARKED" not in prompt


def test_no_signature_texts_are_enumerated_in_code():
    """A list of signatures can never be complete.
    The chrome list holds STRUCTURAL reply markers only — quote
    prefixes, attribution headers, dividers, the RFC "-- " delimiter — and
    must never regain a list of what people's sign-offs say."""
    import ast
    src = (Path(__file__).resolve().parents[2] / "neo" / "channels" / "email_channel.py").read_text()
    tree = ast.parse(src)
    # Strip comments AND docstrings properly — the history is explained in
    # prose right next to the code, and a naive substring scan trips on the
    # explanation instead of on real enumeration.
    docstrings = set()
    for node in ast.walk(tree):
        if isinstance(node, (ast.Module, ast.FunctionDef, ast.AsyncFunctionDef,
                             ast.ClassDef)):
            d = ast.get_docstring(node)
            if d:
                docstrings.add(d)
    literals = [
        n.value for n in ast.walk(tree)
        if isinstance(n, ast.Constant) and isinstance(n.value, str)
        and n.value not in docstrings
    ]
    haystack = " ".join(literals).lower()
    for guessed in ("sent from my", "get outlook", "superhuman", "sent via"):
        assert guessed not in haystack, (
            f"{guessed!r} is enumerated in a string literal — the chrome list "
            "holds structural markers only"
        )


# --- the brain decides, like it would in a web thread -------
#
# "How about echo intelligence like it shouldn't be that different then
# replying in a web thread to echo to do something" / "analyze the whole thing
# like you would a reply in a web thread."
#
# A keyword allow-list can decide "is this a bare yes" and nothing more. It can
# never handle "send it but drop the last paragraph and cc Harley" — which in a
# web thread Neo would simply understand, edit the card, and send. So the
# brain reads the whole reply with the parked draft in context and emits
# [SEND_PARKED] when the instruction amounts to send, revising body and
# recipients as asked.

def test_marker_parsing():
    w, o, body = EC.parse_send_parked("Revised wording.\n\n[SEND_PARKED]")
    assert w is True and o == {} and body == "Revised wording."


def test_marker_carries_recipient_overrides():
    w, o, body = EC.parse_send_parked(
        'New text.\n[SEND_PARKED: {"to": ["member_f@x.com"], "cc": ["h@x.com"]}]')
    assert w is True
    assert o == {"to": ["member_f@x.com"], "cc": ["h@x.com"]}
    assert body == "New text."


def test_a_malformed_override_still_sends_the_parked_text():
    """Better to send the reviewed original than to silently do nothing."""
    w, o, _ = EC.parse_send_parked("[SEND_PARKED: {not json}]")
    assert w is True and o == {}


def test_no_marker_means_no_send():
    w, o, body = EC.parse_send_parked("Which date did you mean?")
    assert w is False and body == "Which date did you mean?"


def test_the_brain_is_told_how_to_send_and_when_not_to():
    prompt = EC._build_prompt(_ctx("send it but drop the last paragraph"),
                              "alex@example.com", store=_ParkedStore())
    assert "[SEND_PARKED]" in prompt
    assert "becomes the body that goes out" in prompt, (
        "the brain must know its revised text is what ships"
    )
    assert "send LATER" in prompt, "a 'send at 4pm' must not send now"
    assert "as you would a draft card in a web thread" in prompt


def test_the_send_path_reads_body_and_recipients_off_the_card_only():
    """G1 — HOST-OWNED ARMING: there is no parameter by which a caller (and
    therefore the model's turn) can inject a body or a recipient list at
    fire time. A revision lives ON the card (meta["body"] /
    meta["recipients_revised"], staged by [SEND_PARKED] and re-confirmed),
    so what the human was shown is what goes out."""
    import inspect
    sig = inspect.signature(EC._fire_confirmed_group_reply)
    for gone in ("override_body", "override_to", "override_cc"):
        assert gone not in sig.parameters, (
            f"{gone} is a fire-time injection channel — G1 removed it")
    src = inspect.getsource(EC._fire_confirmed_group_reply)
    assert 'meta.get("recipients_revised")' in src, (
        "a narrowed set comes off the stored card, nowhere else")
    assert "send_mail(" not in src, (
        "an explicit send_mail drops the thread — this assertion originally "
        "REQUIRED send_mail, which is exactly the bug Alex caught: it "
        "delivered to the right people as a standalone email nobody could "
        "reply to in context"
    )
    assert "reply_all_to_message(" in src


def test_the_marker_is_guarded_by_the_same_rules_as_a_typed_confirmation():
    """It must not become a way around the confirm flow: it only fires when a
    draft is parked, the sender is the requester the confirm went to, and the
    message is 1:1 with Neo."""
    src = (Path(__file__).resolve().parents[2] / "neo" / "channels" / "email_channel.py").read_text()
    block = src[src.index("_wants_send, _overrides, _cleaned"):]
    block = block[:block.index("# Screen the OUTGOING reply.")]
    assert "_find_pending_group_reply" in block
    assert "group_confirm_requester" in block
    assert "_group_participants" in block
    assert "SEND_PARKED ignored (guards)" in block, (
        "a marker that fails the guards must be stripped, never sent"
    )


# --- a parked send must stay IN THE THREAD -----------------
#
# A narrowed-recipient send must not go through send_mail(): that delivers to
# the right people but as a standalone message
# outside the conversation, with no In-Reply-To/References and a different
# conversationId, so nobody could reply in context. The threading primitive
# already existed one function above it — createReplyAll + PATCH + send —
# which is what reply_all_to_message uses to add cc without clobbering
# participants. Narrowing is the same shape.

def test_the_parked_send_never_composes_a_standalone_message():
    import inspect
    src = inspect.getsource(EC._fire_confirmed_group_reply)
    assert "send_mail(" not in src, (
        "send_mail has no In-Reply-To/References and no conversationId — it "
        "produces an email outside the thread, which defeats anchoring"
    )
    assert "reply_all_to_message(" in src


def test_narrowed_recipients_still_go_through_the_reply_draft():
    """So the message keeps threading headers even when the audience shrinks."""
    import inspect
    src = inspect.getsource(EC._fire_confirmed_group_reply)
    assert "to=narrowed_to or None" in src


def test_reply_all_applies_a_narrowed_to_on_the_draft_not_a_new_mail():
    import inspect
    from neo.domain import email_app
    src = inspect.getsource(email_app.AppOnlyGraphClient.reply_all_to_message)
    assert "createReplyAll" in src, "threading comes from replying to the anchor"
    assert '"toRecipients"' in src, "a narrowed set is PATCHed onto that draft"
    assert 'patch["ccRecipients"] = [' in src, (
        "narrowing must also drop the auto-cc set, or 'only Member_f' still cc's "
        "everyone"
    )


def _recording_app_client():
    """An AppOnlyGraphClient whose Graph calls are recorded, not made."""
    from neo.domain import email_app
    c = email_app.AppOnlyGraphClient(
        tenant_id="tid", client_id="cid", client_secret="secret",
        mailbox="echo@example.com",
    )
    calls: list[tuple[str, str]] = []

    def fake(method, path, *, json_body=None, expect_json=True):
        calls.append((method, path))
        # createReplyAll must return a draft id for the draft path to proceed.
        return {"id": "DRAFT-1", "ccRecipients": []} if "createReplyAll" in path else {}

    c._graph_call = fake  # type: ignore[method-assign]
    return c, calls


def test_the_unnarrowed_fast_path_is_preserved():
    """No cc, no to and no attachments -> the plain replyAll action, which
    auto-addresses every participant. That path was always correct and must
    stay. Asserted on BEHAVIOUR: the old version matched a literal line of
    source, so adding the attachments condition 'failed' a path that still
    works exactly as intended."""
    c, calls = _recording_app_client()
    c.reply_all_to_message("MID-1", body_html="hi")
    paths = [p for _m, p in calls]
    assert any(p.endswith("messages/MID-1/replyAll") for p in paths), paths
    assert not any("createReplyAll" in p for p in paths), (
        "no extra recipients and no files means no draft round-trip"
    )


def test_attachments_force_the_draft_path():
    """The one-shot /replyAll action can't carry files, so a reply WITH
    attachments must go through createReplyAll -> attach -> send. Otherwise the
    files are silently dropped and the email goes out without them."""
    c, calls = _recording_app_client()
    c.reply_all_to_message(
        "MID-1", body_html="hi",
        attachments=[{"name": "photo.jpg", "contentType": "image/jpeg",
                      "content": b"bytes"}],
    )
    paths = [p for _m, p in calls]
    assert any("createReplyAll" in p for p in paths), paths
    assert any(p.endswith("messages/DRAFT-1/attachments") for p in paths), paths
    assert any(p.endswith("messages/DRAFT-1/send") for p in paths), paths
    # Files go on BEFORE the send: after /send the message is gone.
    assert paths.index("/users/echo%40example.com/messages/DRAFT-1/attachments") \
        < paths.index("/users/echo%40example.com/messages/DRAFT-1/send")


# ── THE PRIVATE CONFIRMATION MUST NEVER BE THE GROUP BODY ───────────────────
#
# An approval prompt must not reach an outside partner. Two email_reply drafts
# can sit on the same group_anchor_message_id, the newer one's body being Neo's
# PRIVATE confirmation to the requester. The lookup takes the LATEST draft, so a
# matching "send it" would mail the approval prompt to the whole group.

CHROME = (
    "Riley,\n\n"
    "Morgan wrote: can we change the order size?\n\n"
    "Here's what I'd send:\n\n"
    "Morgan, yes, you can change the order size. I'll confirm the total.\n\n"
    "Reply 'send it' and it goes out to Morgan with Alex, Jordan, and Robin "
    "copied."
)

# What Neo's own confirm mail says, which is the other shape of the same bug.
CONFIRM_MAIL = (
    "Here's the reply I have ready for the whole thread:\n\n"
    "Morgan, yes, you can change the order size.\n\n---\n"
    "Reply 'send it' and I'll send this to the whole thread, or edit it in "
    "your Neo task: https://neo.example.com/app/tasks/12"
)

PARTNER_FACING = (
    "Morgan,\n\nYes, you can change the order size. I'll confirm the "
    "new total and send it over this week.\n\n"
    "Thanks,\n\nAlex"
)


@pytest.mark.parametrize("body", [CHROME, CONFIRM_MAIL,
                                  "Reply \"send it\" and I'll fire it off.",
                                  "Say yes and I'll send this to the whole thread.",
                                  "You can edit it in your Neo task first.",
                                  "Review at https://neo.example.com/app/tasks/12",
                                  "Nothing sends until you say so.",
                                  "Tap Send and it goes.",
                                  "Here's the draft I have ready for the group.\n[SEND_PARKED]"])
def test_approval_chrome_is_recognised(body):
    assert EC.looks_like_approval_chrome(body) is True


@pytest.mark.parametrize("body", [
    PARTNER_FACING,
    "Morgan, I'll send the updated quote over once billing confirms.",
    "Thanks for the note. Want me to send the deck as well?",
    "Let me know and I'll send it over this week.",     # plausible outbound
    "Here's the summary everyone asked for. Best,\n\nOwner",
    "",
])
def test_a_real_reply_is_not_mistaken_for_chrome(body):
    assert EC.looks_like_approval_chrome(body) is False


def test_a_confirmation_shaped_turn_is_not_parked_as_the_group_reply(store):
    """End to end: the parked group reply stays the one and only
    sendable draft, and the confirmation goes privately to the requester."""
    _park_group_reply(store)
    tn_before, _row, meta_before = _parked_group_draft(store)
    g2 = FakeGraph()
    follow = _msg(mid="p7", conv="conv-A", body="what about Morgan's question?",
                  to=["echo@example.com"])
    res = EC.process_message(follow, graph=g2, store=store,
                             run_brain=CountingBrain(text=CHROME),
                             echo_addrs=ECHO, slack=object())
    assert res.action == "held"
    # Nothing reached the thread, and the private note went to the requester
    # ALONE — not to Member_f/Member_g/Ashby.
    assert g2.reply_alls == []
    assert len(g2.replies) == 1
    _mid, html, to = g2.replies[0]
    assert to == ["bob@example.com"]
    assert "Morgan" in html
    # The parked draft is untouched and still the only one.
    tn, _row2, meta = _parked_group_draft(store)
    assert tn == tn_before
    assert meta["body"] == meta_before["body"]
    assert meta["draft_id"] == meta_before["draft_id"]
    drafts = [m for m in store.list_vulcan_messages(tn) if m.get("kind") == "draft"]
    assert len(drafts) == 1, "a confirmation must never become a second draft"


def test_a_send_it_after_that_turn_sends_the_partner_facing_body(store):
    """...and the requester's "send it" still works — on the RIGHT body."""
    _park_group_reply(store, brain=CountingBrain(text=PARTNER_FACING))
    EC.process_message(_msg(mid="p8a", conv="conv-A", body="what about Morgan?",
                            to=["echo@example.com"]),
                       graph=FakeGraph(), store=store,
                       run_brain=CountingBrain(text=CHROME),
                       echo_addrs=ECHO, slack=object())
    g3 = FakeGraph()
    res = EC.process_message(_msg(mid="p8b", conv="conv-A", body="send it",
                                  to=["echo@example.com"]),
                             graph=g3, store=store, run_brain=_forbidden_brain,
                             echo_addrs=ECHO, slack=object())
    assert res.action == "sent"
    assert len(g3.reply_alls) == 1
    anchor, html = g3.reply_alls[0]
    assert anchor == "g1"
    assert "new total" in html
    assert "send it&#x27;" not in html.lower() and "Neo task" not in html


def test_an_already_parked_confirmation_is_skipped_by_the_lookup(store):
    """Such rows may ALREADY be parked, so the lookup has to defuse
    them: with a chrome draft parked NEWER than the real one, "the pending
    group reply" is still the real one."""
    _park_group_reply(store, brain=CountingBrain(text=PARTNER_FACING))
    tn, _row, good = _parked_group_draft(store)
    bad = dict(good)
    bad["draft_id"] = "emailreply-p9-deadbeef"
    bad["body"] = CHROME
    store.append_vulcan_message(
        task_number=tn, author="echo", source="email", kind="draft",
        draft_id=bad["draft_id"], draft_meta_json=json.dumps(bad),
        now=int(__import__("time").time()) + 1,
    )
    _tn, _r, found = _parked_group_draft(store)
    assert found["draft_id"] == good["draft_id"]
    assert "new total" in found["body"]


def test_the_send_path_refuses_a_confirmation_body_outright(store):
    """Last gate. However a chrome body got parked — an old row, a web edit —
    the send refuses rather than mailing it to the partner."""
    _park_group_reply(store)
    tn, row, meta = _parked_group_draft(store)
    meta["body"] = CHROME
    store.update_vulcan_draft(tn, meta["draft_id"],
                              draft_meta_json=json.dumps(meta))
    g = FakeGraph()
    ctx = EC.context_from_message(
        _msg(mid="p10", conv="conv-A", body="send it", to=["echo@example.com"]))
    res = EC._fire_confirmed_group_reply(
        ctx, graph=g, store=store, task_number=tn, draft_row=row, meta=meta)
    assert res.action == "error"
    assert g.reply_alls == [] and g.replies == [] and g.sent == []
    assert not json.loads(
        [m for m in store.list_vulcan_messages(tn)
         if m.get("kind") == "draft"][-1]["draft_meta_json"]
    ).get("sent"), "a refused send must not mark the draft sent"


def test_a_staged_revision_is_screened_too(store):
    """A [SEND_PARKED]-staged revision goes through the same last gate when
    the requester later confirms — staging is not a way around it."""
    _park_group_reply(store)
    tn, row, meta = _parked_group_draft(store)
    meta["body"] = CHROME        # exactly what a staged revision writes
    store.update_vulcan_draft(tn, meta["draft_id"],
                              draft_meta_json=json.dumps(meta))
    g = FakeGraph()
    ctx = EC.context_from_message(
        _msg(mid="p11", conv="conv-A", body="send it", to=["echo@example.com"]))
    res = EC._fire_confirmed_group_reply(
        ctx, graph=g, store=store, task_number=tn, draft_row=row, meta=meta)
    assert res.action == "error"
    assert g.reply_alls == []


def test_send_parked_stages_a_revision_instead_of_sending(store):
    """G1 — the brain's [SEND_PARKED] no longer transmits ANYTHING. The brain
    ran with full tools (its context carries tool output, i.e. an injection
    surface), so its marker only STAGES: the card takes the revised body and
    narrowed recipients, and the requester gets a fresh private confirm. The
    group sees nothing until the requester's own plain yes or web tap."""
    _park_group_reply(store)
    g = FakeGraph()
    res = EC.process_message(
        _msg(mid="s1", conv="conv-A",
             body="send it but drop the last paragraph",
             to=["echo@example.com"]),
        graph=g, store=store,
        run_brain=CountingBrain(
            text='Revised text for the group.\n'
                 '[SEND_PARKED: {"to": ["member_f@x.com"]}]'),
        echo_addrs=ECHO, slack=object())
    assert res.action == "done"
    assert g.reply_alls == [], "the GROUP must get nothing on a staging turn"
    tn, _row, meta = _parked_group_draft(store)
    assert meta["body"] == "Revised text for the group."
    assert meta["recipients_revised"] == {"to": ["member_f@x.com"], "cc": []}
    assert meta.get("sent") is not True
    # The requester alone got the re-confirm, carrying the REVISED text.
    assert len(g.replies) == 1
    _mid, html, to = g.replies[0]
    assert to == ["bob@example.com"]
    assert "Revised text for the group." in html


def test_a_confirmed_send_uses_the_staged_narrowed_recipients(store):
    """After staging, the requester's plain yes fires the STORED card: the
    narrowed set rides meta["recipients_revised"], threaded on the anchor."""
    _park_group_reply(store)
    tn, row, meta = _parked_group_draft(store)
    meta["recipients_revised"] = {"to": ["member_f@x.com"], "cc": []}
    store.update_vulcan_draft(tn, meta["draft_id"],
                              draft_meta_json=json.dumps(meta))
    g = FakeGraph()
    ctx = EC.context_from_message(
        _msg(mid="s2", conv="conv-A", body="send it", to=["echo@example.com"]))
    res = EC._fire_confirmed_group_reply(
        ctx, graph=g, store=store, task_number=tn, draft_row=row, meta=meta)
    assert res.action == "sent"
    assert g.reply_alls == [], "a narrowed send must not re-inflate"
    assert len(g.replies) == 1
    assert g.replies[0][2] == ["member_f@x.com"]


# ── people approve in ordinary English ──────────────────────────────────────
#
# "Your response is good to go" must fire: its words belong on the allow-list
# and "good to go" is a consent core.

@pytest.mark.parametrize("body", [
    "Your response is good to go",
    "your response is good to go.",
    "The draft is good to go",
    "good to go",
    "ready to go",
    "go for it",
    "fire away",
    "send away",
    "all set, send it",
    "Your reply is ready to go\n\nBest,\nAlex",
])
def test_ordinary_english_approvals_fire(body):
    assert EC.is_send_confirmation(body) is True


@pytest.mark.parametrize("body", [
    "your response is good to go to Member_f only",     # qualified
    "the response is not good to go",              # negated
    "is the response good to go?",                 # a question back
    "good to go after you fix the date",           # conditional
    "your response is good",                       # no consent core
    "send the response to morgan@vendor.example",  # names a recipient
])
def test_the_widened_list_still_refuses_anything_qualified(body):
    assert EC.is_send_confirmation(body) is False
