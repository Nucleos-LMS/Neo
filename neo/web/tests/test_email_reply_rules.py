"""The email reply rules, enforced in CODE.

The failure: the owner forwarded a
three-party thread to the assistant's mailbox and wrote "reply all on this
thread". The reply

  1. went ONLY to the owner — the forward is To: neo@ alone, and the 1:1
     auto-send replyAll'd on it, so Graph addressed the forwarder;
  2. was From neo@ but closed "Best, Avery";
  3. promised "I'll call Morgan" in the owner's name.

These were prompt rules that kept regressing. Each guard below is pinned by a
test that fails when the guard is removed (mutation-checked when written).

Recipients follow one protocol: the forward gets a PREVIEW
back to the requester only (that 1:1 reply was right as a preview), listing
the To/Cc; the requester's "go" sends it to the original thread.

Nothing here can send: every Graph client is a fake, and the one real
AppOnlyGraphClient test replaces its HTTP layer.
"""
from __future__ import annotations

import html
import json
import sys
from pathlib import Path

import pytest

_REPO = Path(__file__).resolve().parents[3]
# Relative to THIS file, never the deployed tree (the promotion gate runs the
# suite in a detached worktree).
sys.path.insert(0, str(_REPO))

from neo.channels import email_channel as ec            # noqa: E402
from neo.channels.email import send_poll                # noqa: E402
from neo.core import sensitivity                        # noqa: E402
from neo.domain import email_addressing, email_app, email_voice, org_people  # noqa: E402

NEO = "neo@example.com"
OWNER = "owner@example.com"
MEMBER_H = "riley@partner.example"
MEMBER_E = "jordan@partner.example"
OFFICE = "office@partner.example"

PEOPLE = ["Owen Ownerly", "Riley Example", "Jordan Example"]

ACCOUNT_BODY = (
    "Neo,\n\nPls look this info up and reply all on this thread with it, thanks\n\n"
    "---------- Forwarded message ---------\n"
    f"From: Riley Example < {MEMBER_H} >\n"
    "Date: Monday, November 23, 2026 at 1:55 PM PST\n"
    "Subject: Re: FW: Acme Account Check - Reply Needed\n"
    f"To: Owen Ownerly <{OWNER}>, jordan <{MEMBER_E}>\n"
    f" Cc: Office <{OFFICE}>\n\n"
    "Owen,\n\nMorgan has a question about the project dates. I just "
    "spoke with Morgan on the phone and said that you will call back "
    "to confirm.\n\nThank you,\nRiley\n"
)

BRAIN_REPLY = (
    "Hi Riley,\n\nThe project ran from "
    "January to March. I'll call Morgan to confirm.\n\n"
    "Best,\n\nOwen"
)


class _Graph:
    """Records every send; transmits nothing."""

    def __init__(self):
        self.reply_all, self.reply, self.sends = [], [], []

    def reply_all_to_message(self, mid, *, body_html, cc=None, to=None, attachments=None):
        self.reply_all.append({"mid": mid, "to": to, "cc": cc, "html": body_html})
        return {"to": to or [OWNER], "cc": list(cc or [])}

    def reply_to_message(self, mid, *, body_html):
        self.reply.append({"mid": mid, "html": body_html})

    def send_mail(self, *, to, subject, body_html, cc=None, attachments=None, save_to_sent=True):
        self.sends.append({"to": list(to), "cc": list(cc or []), "subject": subject,
                           "html": body_html})

    def get_message(self, mid):
        return {}


class _Result:
    def __init__(self, text):
        self.final_text = text
        self.final_block = text
        self.session_id = "sess-1"
        self.error = None


def _msg(body=ACCOUNT_BODY, *, to=(NEO,), cc=(),
         subject="Fwd: Acme Account Check - Reply Needed"):
    return {
        "id": "AAMk-fwd-1", "conversationId": "conv-fwd-1",
        "internetMessageId": "<fwd@x>", "subject": subject,
        "body": {"contentType": "text", "content": body},
        "from": {"emailAddress": {"address": OWNER}},
        "internetMessageHeaders": [{"name": "X-MS-Exchange-Organization-AuthAs", "value": "Internal"}],
        "toRecipients": [{"emailAddress": {"address": a}} for a in to],
        "ccRecipients": [{"emailAddress": {"address": a}} for a in cc],
        "isDraft": False, "webLink": "",
    }


@pytest.fixture
def store(tmp_path):
    from neo.core.storage import Store
    return Store(tmp_path / "state.db")


@pytest.fixture(autouse=True)
def _offline(monkeypatch, tmp_path):
    monkeypatch.setattr(email_addressing, "echo_addresses", lambda: {NEO})
    monkeypatch.setattr(
        email_addressing, "should_respond",
        lambda **_kw: type("D", (), {"respond": True, "reason": "addressed",
                                     "confidence": 0.9})())
    monkeypatch.setattr(ec, "_requester_domain_allowed", lambda _a: True)
    monkeypatch.setattr(ec, "_org_domain", lambda: "")           # no onboarding
    monkeypatch.setattr(ec, "_canonical", lambda a, store=None: (a or "").strip().lower())
    monkeypatch.setattr(ec, "_requester_is_owner", lambda r: (r or "") == OWNER)
    monkeypatch.setattr(ec, "WORKSPACE_BASE", tmp_path / "ws")
    monkeypatch.setattr(sensitivity, "classify", lambda *_a, **_kw: "share")
    monkeypatch.setattr(org_people, "person_names", lambda **_kw: list(PEOPLE))
    monkeypatch.setattr(org_people, "assistant_name", lambda **_kw: "Neo")


def _brain(text=BRAIN_REPLY):
    return lambda **_kw: _Result(text)


def _thread(store):
    with store._conn() as c:
        rows = c.execute("SELECT body, kind, draft_meta_json FROM vulcan_thread_messages "
                         "ORDER BY id").fetchall()
    return [dict(zip(("body", "kind", "meta"), r)) for r in rows]


# --- 1. recipients: preview to the requester, then "go" to the thread -------
#
# The protocol: a forward + "reply all" gets a PREVIEW back to
# the requester only, in the same thread, listing the To/Cc; their "go" sends
# the approved body to the ORIGINAL thread. A first-message direct send to the
# thread is wrong; so is a "go" that re-previews.

SAM = "sam@partner.example"
FRANK = "frank@partner.example"
ADMIN = "admin-team@partner.example"

# The Contoso forward, with a mail client's odd header shape (spaces
# inside <>, a leading space before Cc:, To = the owner).
CONTOSO_BODY = (
    "---------- Forwarded message ---------- \n"
    f"From: sam Example < {SAM} > \n"
    "Date: Monday, November 23, 2026 at 2:13 PM PST \n"
    "Subject: Re: Contoso shared documents with you \n"
    f"To: Owen Ownerly <{OWNER}> \n"
    f" Cc: Frank Example <{FRANK}>, Admin Team <{ADMIN}>\n\n"
    "Please see below for the project summary and next steps.\n"
)
CONTOSO_DRAFT = (
    "Hi Sam,\n\nThanks, this is helpful. Would the $100 fee "
    "still apply?\n\nBest,\n\nOwen"
)


def _go_msg(text, *, mid="AAMk-go-1", conv="conv-fwd-1", to=(NEO,), cc=()):
    m = _msg(text, to=to, cc=cc, subject="RE: Fwd: whatever")
    m["id"], m["conversationId"] = mid, conv
    return m


def _no_brain(**_kw):
    raise AssertionError("a clear go must fire the parked card, never re-run the brain")


def _preview_text(g):
    return html.unescape(g.reply_all[0]["html"]).replace("<br>", "\n")


def test_account_forward_previews_to_the_requester_only(store):
    g = _Graph()
    res = ec.process_message(_msg(), graph=g, store=store, run_brain=_brain())

    assert res.action == "held", res
    assert not g.sends and not g.reply, "nothing reaches the thread on message one"
    assert len(g.reply_all) == 1
    pv = g.reply_all[0]
    assert pv["mid"] == "AAMk-fwd-1", "in the SAME email thread"
    assert pv["to"] == [OWNER], "to the requester only"
    text = _preview_text(g)
    assert f"To: {MEMBER_H}, {MEMBER_E}" in text, "the preview lists who it WILL go to"
    assert f"Cc: {OFFICE}, {OWNER}" in text
    assert NEO not in text.split("Here's the reply")[1].split("Hi Riley")[0]


def test_forward_parks_a_card_with_the_original_threads_recipients(store):
    ec.process_message(_msg(), graph=_Graph(), store=store, run_brain=_brain())
    card = next(json.loads(m["meta"]) for m in _thread(store) if m["kind"] == "draft")
    assert card["to"] == [MEMBER_H, MEMBER_E]
    assert card["cc"] == [OFFICE, OWNER], "orig Cc kept as Cc; the forwarder stays on"
    assert NEO not in card["to"] + card["cc"], "never cc the assistant itself"
    assert card["reply_mode"] == "new"
    assert card["group_confirm_requester"] == OWNER
    assert card["subject"] == "Re: FW: Acme Account Check - Reply Needed"


@pytest.mark.parametrize("go", [
    "Looks good, send it\n\nOn Mon, Nov 23, 2026 at 3:00 PM, Neo < neo@example.com > "
    "wrote: \n Hi Sam,\n\nThanks, this is helpful.\n\nBest,\n\nOwen From: Owen "
    "Ownerly <owner@example.com>\n Sent: Monday\n To: Neo <neo@example.com>\n",
    "go",
    "yes",
])
def test_contoso_go_sends_the_parked_reply_to_the_original_thread(store, go):
    g = _Graph()
    ec.process_message(_msg(CONTOSO_BODY,
                            subject="Fwd: Contoso shared documents"),
                       graph=g, store=store, run_brain=_brain(CONTOSO_DRAFT))
    assert not g.sends and len(g.reply_all) == 1      # the preview, to Owen only

    res = ec.process_message(_go_msg(go), graph=g, store=store, run_brain=_no_brain)

    assert res.action == "sent", res
    assert len(g.reply_all) == 1, "a clear go never re-previews"
    assert len(g.sends) == 1
    sent = g.sends[0]
    assert sent["to"] == [SAM]
    assert sent["cc"] == [FRANK, ADMIN, OWNER]
    assert NEO not in sent["to"] + sent["cc"]
    assert sent["subject"].startswith("Re: Re: Contoso") or \
        sent["subject"].startswith("Re: Contoso")
    text = html.unescape(sent["html"]).replace("<br>", "\n")
    assert "$100 fee" in text
    assert "Looks good" not in text, "the requester's go is not quoted out"


def test_a_second_go_does_not_send_twice(store):
    g = _Graph()
    ec.process_message(_msg(CONTOSO_BODY), graph=g, store=store,
                       run_brain=_brain(CONTOSO_DRAFT))
    ec.process_message(_go_msg("go"), graph=g, store=store, run_brain=_no_brain)
    ec.process_message(_go_msg("send it", mid="AAMk-go-2"), graph=g, store=store,
                       run_brain=_brain("Already sent."))
    assert len(g.sends) == 1


def test_go_from_someone_else_does_not_fire(store):
    g = _Graph()
    ec.process_message(_msg(CONTOSO_BODY), graph=g, store=store,
                       run_brain=_brain(CONTOSO_DRAFT))
    other = _go_msg("send it")
    other["from"] = {"emailAddress": {"address": "someone.else@example.com"}}
    ec.process_message(other, graph=g, store=store, run_brain=_brain("Noted."))
    assert not g.sends


def test_an_edit_revises_the_card_and_re_previews_without_sending(store):
    g = _Graph()
    ec.process_message(_msg(CONTOSO_BODY), graph=g, store=store,
                       run_brain=_brain(CONTOSO_DRAFT))
    ec.process_message(_go_msg("change it to say Friday instead"), graph=g,
                       store=store, run_brain=_brain(CONTOSO_DRAFT + " Friday works."))
    assert not g.sends
    assert len(g.reply_all) == 2 and g.reply_all[1]["to"] == [OWNER]
    cards = [json.loads(m["meta"]) for m in _thread(store) if m["kind"] == "draft"]
    assert len(cards) == 1 and "Friday works" in cards[0]["body"]


def test_plain_one_to_one_mail_still_auto_replies_in_thread(store):
    g = _Graph()
    res = ec.process_message(_msg("Can you look up the PTO policy?"), graph=g,
                             store=store, run_brain=_brain("Here it is.\n\nBest,\n\nNeo"))
    assert res.action == "sent"
    assert len(g.reply_all) == 1 and not g.sends


def test_forward_header_naming_neo_never_puts_neo_on_the_reply():
    fwd = ec._parse_forward_originals(
        "Fwd: x", ACCOUNT_BODY.replace(f"Cc: Office <{OFFICE}>", f"Cc: Office <{OFFICE}>, {NEO}"))
    to, cc = ec._forward_reply_recipients(fwd, OWNER, {NEO})
    assert NEO not in to + cc
    assert to == [MEMBER_H, MEMBER_E] and cc == [OFFICE, OWNER]


def test_forward_parser_keeps_to_and_cc_apart():
    fwd = ec._parse_forward_originals("Fwd: x", ACCOUNT_BODY)
    assert fwd["to"] == [OWNER, MEMBER_E]
    assert fwd["cc"] == [OFFICE]


# --- 1b. every email thread is a task in the requester's web app ------------

def test_the_forward_and_its_preview_are_mirrored_into_the_owners_task(store):
    ec.process_message(_msg(), graph=_Graph(), store=store, run_brain=_brain())
    t = store.get_task_by_thread_ts("email-conv-fwd-1")
    assert t and t["owner_email"] == OWNER
    rows = _thread(store)
    inbound = [m for m in rows if m["kind"] != "draft" and "Acme" in (m["body"] or "")
               and "Forwarded message" in (m["body"] or "")]
    assert len(inbound) == 1, "the inbound mail, exactly once"
    assert any(m["kind"] == "draft" and "Hi Riley" in json.loads(m["meta"])["body"]
               for m in rows)


def test_the_go_and_real_recipients_land_in_the_task(store):
    g = _Graph()
    ec.process_message(_msg(CONTOSO_BODY), graph=g, store=store,
                       run_brain=_brain(CONTOSO_DRAFT))
    ec.process_message(_go_msg("go"), graph=g, store=store, run_brain=_no_brain)
    bodies = [m["body"] or "" for m in _thread(store)]
    sent_note = next(b for b in bodies if b.startswith("Confirmed — sent"))
    assert SAM in sent_note and ADMIN in sent_note


def test_test_1_2_the_request_is_in_the_task_while_neo_works(store):
    """"Test 1 2": the task must exist, owned by the requester and
    showing the request, BEFORE the reply exists."""
    seen = {}

    def brain(**kw):
        t = store.get_task(kw["task_number"])
        seen["owner"] = t["owner_email"]
        seen["bodies"] = [m["body"] for m in store.list_vulcan_messages(kw["task_number"])]
        return _Result("Here's your week.\n\n[DISPOSITION: done]")

    g = _Graph()
    m = _msg("Brief me for my week pls thanks", subject="Test 1 2")
    res = ec.process_message(m, graph=g, store=store, run_brain=brain)
    assert seen["owner"] == OWNER
    assert seen["bodies"] == ["Brief me for my week pls thanks"]
    assert res.action == "done"
    assert len(g.reply_all) == 1 and g.reply_all[0]["to"] == [OWNER], "answered by email"
    bodies = [x["body"] for x in _thread(store)]
    assert bodies.count("Brief me for my week pls thanks") == 1


def test_an_empty_turn_is_never_silent(store):
    g = _Graph()
    res = ec.process_message(_msg("Brief me", subject="Test 1 2"), graph=g,
                             store=store, run_brain=_brain(""))
    assert res.action == "skipped"
    assert len(g.reply_all) == 1 and g.reply_all[0]["to"] == [OWNER]
    assert any("didn't finish" in (x["body"] or "") for x in _thread(store))


def test_a_crashed_turn_notes_the_task_but_mails_nothing(store):
    """The poller retries an 'error', so a mail per retry would be spam."""
    def boom(**_kw):
        raise RuntimeError("cli died")
    g = _Graph()
    for _ in range(2):
        res = ec.process_message(_msg("Brief me"), graph=g, store=store, run_brain=boom)
        assert res.action == "error"
    assert not g.reply_all and not g.sends
    notes = [x for x in _thread(store) if "didn't finish" in (x["body"] or "")]
    assert len(notes) == 1


# --- 2. the approval poller sends to what the approver saw -------------------

def test_send_poll_sends_an_approved_forward_to_the_listed_recipients(monkeypatch):
    monkeypatch.setattr(send_poll, "assert_can_send", lambda _k: None)
    g = _Graph()

    class _S:
        def mark_email_send_sent(self, *a): pass

    monkeypatch.setattr(send_poll, "_mirror_sent", lambda *a, **k: None)
    rec = {"request_id": "r1", "status": "approved", "body": "x",
           "reply_message_id": "AAMk-fwd-1", "requester": OWNER,
           "to": [MEMBER_H, MEMBER_E], "cc": [OFFICE, OWNER, NEO], "channel_id": "C"}
    assert send_poll.process_one(rec, graph=g, store=_S(), slack=None) == "sent"
    assert not g.reply, "/reply narrows to the sender — the silent drop"
    assert g.reply_all[0]["to"] == [MEMBER_H, MEMBER_E]
    assert g.reply_all[0]["cc"] == [OFFICE, OWNER], "and never the assistant itself"


def test_slack_approval_row_lists_the_forwards_original_thread():
    class _C:
        subject = "Fwd: x"
        body = ACCOUNT_BODY
        from_addr = OWNER
        to_addrs = [NEO]
        cc_addrs = []
    to, cc = ec._approval_recipients(_C())
    assert to == [MEMBER_H, MEMBER_E] and cc == [OFFICE, OWNER]


# --- 3. sign-off: a mail From the assistant never signs as a person ---------

def test_the_preview_and_the_sent_body_sign_as_neo_not_the_owner(store):
    g = _Graph()
    ec.process_message(_msg(), graph=g, store=store, run_brain=_brain())
    pv = _preview_text(g).split("---")[0]
    assert "Best,\n\nNeo" in pv and "Best,\n\nOwen" not in pv
    ec.process_message(_go_msg("go"), graph=g, store=store, run_brain=_no_brain)
    text = html.unescape(g.sends[0]["html"]).replace("<br>", "\n")
    assert text.rstrip().endswith("Neo")
    assert not text.rstrip().endswith("Owen")
    assert "Hi Riley" in text, "only the sign-off is touched, never body prose"


@pytest.mark.parametrize("body,expect", [
    ("Hi,\n\nDone.\n\nBest,\n\nOwen", "Hi,\n\nDone.\n\nBest,\n\nNeo"),
    ("Done.\n\nBest regards, Owen Ownerly", "Done.\n\nBest regards, Neo"),
    ("Done.\nThanks,\nOwen", "Done.\nThanks,\nNeo"),
    ("Done.\n— Owen", "Done.\n— Neo"),
    # NOT a sign-off — left alone:
    ("I talked to Owen about it.", None),
    ("Owen asked me to send this.\n\nBest,\nNeo", None),
    ("Thanks, Owen!", None),                         # thanking him, not signing
    ("Done.\n\nBest,\nSomeone Unknown", None),        # not an org person
    ("Best,\nOwen\n\nP.S. one more thing", None),     # not the final block
])
def test_repair_signoff_plain(body, expect):
    out, who = email_voice.repair_signoff(body, names=PEOPLE, assistant="Neo")
    if expect is None:
        assert who is None and out == body
    else:
        assert out == expect and who


def test_repair_signoff_html_both_shapes_and_the_footer():
    esc = html.escape(BRAIN_REPLY).replace("\n", "<br>")
    out, who = email_voice.repair_signoff_html(esc, names=PEOPLE, assistant="Neo")
    assert who == "Owen" and out.endswith("Best,<br><br>Neo")
    assert "Hi Riley" in out

    rich = ('<p>Hi Riley,</p><p>Done.</p><p>Best,</p><p><span>Owen Ownerly'
            '<img alt="Owen Ownerly" src="sig.png"></span></p><p style="color:#6b7280">&mdash;<br>Follow this thread with Neo: '
            '<a href="https://x/app/tasks/1">https://x/app/tasks/1</a></p>')
    out, who = email_voice.repair_signoff_html(rich, names=PEOPLE, assistant="Neo")
    assert who == "Owen Ownerly"
    assert '<span>Neo<img alt="Owen Ownerly" src="sig.png"></span>' in out, (
        "text node only, never an attribute")
    assert "Follow this thread with Neo" in out


def test_choke_point_rewrites_every_send_from_the_assistant_mailbox(monkeypatch):
    """The real AppOnlyGraphClient, HTTP layer replaced: reply, replyAll and
    sendMail from the assistant mailbox all go through the guard."""
    monkeypatch.setattr(email_app, "assert_can_send", lambda _k: None)
    calls = []
    c = email_app.AppOnlyGraphClient.__new__(email_app.AppOnlyGraphClient)
    c.mailbox = NEO

    def _call(method, path, json_body=None, expect_json=True, **_k):
        calls.append((path, json.dumps(json_body or {})))
        return {"id": "draft-1", "toRecipients": [], "ccRecipients": []}

    c._graph_call = _call
    c._mailbox_path = lambda suffix: suffix
    body = html.escape(BRAIN_REPLY).replace("\n", "<br>")
    c.reply_to_message("m1", body_html=body)
    c.reply_all_to_message("m1", body_html=body)
    c.reply_all_to_message("m1", body_html=body, to=[MEMBER_H])
    c.send_mail(to=[MEMBER_H], subject="s", body_html=body)
    bodies = [b for _p, b in calls if "Best," in b]
    assert len(bodies) == 4
    for b in bodies:
        assert "Best,<br><br>Neo" in b and "Best,<br><br>Owen" not in b


def test_a_send_via_user_mailbox_keeps_its_own_signature(monkeypatch):
    out = email_voice.guard_outbound_html("Best,<br>Owen", mailbox=OWNER, names=PEOPLE,
                                          assistant="Neo")
    assert out == "Best,<br>Owen"


def test_person_names_includes_the_requester_from_their_address(monkeypatch):
    monkeypatch.undo()
    monkeypatch.setattr(org_people, "_db_path", lambda db=None: None)
    monkeypatch.setattr(org_people, "primary_email", lambda **_k: "")
    monkeypatch.setattr(org_people, "assistant_name", lambda **_k: "Neo")
    assert "Dana Q" in org_people.person_names(extra_emails=("dana.q@example.com",))
    assert "Neo" not in org_people.person_names(extra_emails=("neo@example.com",))


# --- 4. commitment lint: flagged into the task thread -----------------------

def test_commitment_on_the_parked_forward_is_flagged_into_the_task(store):
    ec.process_message(_msg(), graph=_Graph(), store=store, run_brain=_brain())
    notes = [m["body"] for m in _thread(store) if "Check before sending" in (m["body"] or "")]
    assert notes, "the 'I'll call Morgan' promise must reach a human"
    assert "I'll call Morgan to confirm." in notes[0]


def test_commitment_in_an_auto_sent_reply_is_flagged(store):
    ec.process_message(_msg("When can you get me the report?"), graph=_Graph(), store=store,
                       run_brain=_brain("Hi,\n\nI'll send the report tomorrow.\n\nBest,\n\nNeo"))
    assert any("promise nobody has agreed" in (m["body"] or "") for m in _thread(store))


@pytest.mark.parametrize("text,hit", [
    ("I'll call Morgan to confirm.", True),
    ("I will send the report tomorrow.", True),
    ("I'm going to send the file Friday.", True),
    ("Owen will call them back.", False),
    ("I found the records.", False),
    ("Let me know if you need anything else.", False),
])
def test_commitment_flags(text, hit):
    assert bool(email_voice.commitment_flags(text)) is hit
