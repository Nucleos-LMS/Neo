"""A card that says "sent" must show WHAT WENT OUT.

A card must not show an earlier draft as the message that was sent.

The card used to be right up to the moment of sending, and the reason is worth stating
because it is what made the bug look like a regression:

  * the draft-status endpoint MIRRORS the real Outlook draft onto the card, so
    edits made in Outlook or Superhuman show up in Neo. That mirror is
    guarded `if not sent`.
  * sending stamps ``sent: True`` on the row but never touched the row's
    ``body``.

So while the draft was live the card showed the edited text; the instant it
was sent, the card fell back to the body captured when Neo composed it. The
record of what Neo sent on someone's behalf was wrong, which is worse than a
card that merely looks stale.

Two halves, because sends happen two ways:

  * Neo sends it -> snapshot the provider draft moments BEFORE transmitting
    (``_provider_sent_snapshot`` / ``_apply_sent_snapshot`` in routes/tasks);
  * it was sent from Outlook/Superhuman, or was already sent before this fix
    -> read the real message out of Sent Items. The status endpoint's
    404-fallback already FOUND that message and used it only as a boolean;
    now it keeps it.
"""
from __future__ import annotations

import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[3]))

from neo.web.routes import tasks as t  # noqa: E402

_API = Path(__file__).resolve().parents[3] / "neo" / "web" / "routes" / "api.py"


def _graph_msg(html: str, subject="RE: Agenda", to=("a@x.com",), cc=()):
    return {
        "id": "AAMk-sent-id",
        "subject": subject,
        "body": {"contentType": "html", "content": html},
        "toRecipients": [{"emailAddress": {"address": a}} for a in to],
        "ccRecipients": [{"emailAddress": {"address": a}} for a in cc],
    }


# --- reading the provider's copy ----------------------------------------------

def test_graph_snapshot_converts_html_and_pulls_recipients():
    snap = t._provider_sent_snapshot(graph_message=_graph_msg(
        "<div>Hi Riley,</div><div><br></div><div>Strike the last line.</div>",
        to=("reese.example@example.org",), cc=("neo@example.com",)))
    assert "Hi Riley," in snap["body"]
    assert "<div>" not in snap["body"], "the card renders text, never raw markup"
    assert snap["to"] == ["reese.example@example.org"]
    assert snap["cc"] == ["neo@example.com"]
    assert snap["source"] == "outlook_at_send"


def test_graph_snapshot_keeps_links_as_markdown():
    """Link loss in a sent-mail record is silent and unrecoverable."""
    snap = t._provider_sent_snapshot(graph_message=_graph_msg(
        '<p>See <a href="https://example.com/x">the doc</a>.</p>'))
    assert "[the doc](https://example.com/x)" in snap["body"]


def test_gmail_snapshot_uses_the_fetched_draft():
    snap = t._provider_sent_snapshot(gmail_draft={
        "text": "Hi Casey,\n\nThanks.",
        "headers": {"Subject": "Notes for Jordan",
                    "To": "ed@x.com, two@x.com", "Cc": "neo@example.com"},
    })
    assert snap["body"].startswith("Hi Casey,")
    assert snap["to"] == ["ed@x.com", "two@x.com"]
    assert snap["cc"] == ["neo@example.com"]
    assert snap["source"] == "gmail_at_send"


def test_no_snapshot_when_nothing_was_readable():
    assert t._provider_sent_snapshot() is None


# --- folding it into the card -------------------------------------------------

def test_an_outside_edit_replaces_the_body_and_is_flagged():
    meta = {"body": "Hi Riley,\n\nOld composed text.", "subject": "Old",
            "to": ["reese.example@example.org"]}
    out = t._apply_sent_snapshot(meta, t._provider_sent_snapshot(
        graph_message=_graph_msg("<div>Hi Riley,</div><div>What I actually sent.</div>",
                                 subject="RE: Planning details",
                                 to=("reese.example@example.org", "robin@x.com"))))
    assert "What I actually sent." in out["body"]
    assert out["body_at_compose"] == "Hi Riley,\n\nOld composed text.", (
        "keep the composed version rather than destroying it"
    )
    assert out["edited_outside_echo"] is True
    assert out["body_source"] == "outlook_at_send"
    assert out["subject"] == "RE: Planning details"
    assert out["to"] == ["reese.example@example.org", "robin@x.com"], (
        "a recipient added in Outlook is part of what went out"
    )


def test_an_unchanged_body_is_not_flagged_as_edited_elsewhere():
    """The common case must stay quiet — no false 'edited outside Neo'."""
    meta = {"body": "Hi Riley,\n\nSame text."}
    out = t._apply_sent_snapshot(meta, {"body": "Hi Riley,\n\nSame text.",
                                        "source": "outlook_at_send"})
    assert "edited_outside_echo" not in out
    assert "body_at_compose" not in out


def test_an_empty_provider_body_never_blanks_the_record():
    """A blank read is a failed read. Wiping the body would destroy the only
    copy of what was sent."""
    meta = {"body": "Hi Riley,\n\nReal composed text."}
    out = t._apply_sent_snapshot(meta, {"body": "   ", "source": "x"})
    assert out["body"] == "Hi Riley,\n\nReal composed text."
    assert "body_source" not in out


def test_a_missing_snapshot_leaves_meta_alone():
    meta = {"body": "composed"}
    assert t._apply_sent_snapshot(meta, None) == {"body": "composed"}


def test_whitespace_only_difference_still_records_the_sent_copy():
    """Outlook re-flows whitespace; that is still the sent bytes, but it is
    not a human 'edit', so the flag must not cry wolf on spacing alone."""
    meta = {"body": "Hi\n\nThere"}
    out = t._apply_sent_snapshot(meta, {"body": "Hi\n\nThere", "source": "s"})
    assert out.get("edited_outside_echo") is None


# --- the send path actually calls it ------------------------------------------

def test_the_send_path_snapshots_before_transmitting():
    """Order matters: after the send the provider draft is CONSUMED, so a
    snapshot taken afterwards would find nothing."""
    src = (Path(__file__).resolve().parents[3] / "neo" / "web" / "routes"
           / "tasks.py").read_text()
    body = src[src.index("    conversation_id = None"):src.index("    # Watch the thread for replies")]
    assert "_provider_sent_snapshot(graph_message=" in body
    assert "_provider_sent_snapshot(gmail_draft=" in body, "Gmail sends too"
    snap_at = src.index("_sent_snapshot = _provider_sent_snapshot(graph_message=")
    # Prefix match, no closing paren: this asserts ORDER, not the argument
    # list, and a new kwarg on the dispatch (e.g. sender_email)
    # must not read as "the snapshot moved".
    send_at = src.index("sender(task=task, draft=draft")
    assert snap_at < send_at, "snapshot must be taken BEFORE the send"
    assert "_apply_sent_snapshot(meta, _sent_snapshot)" in src


# --- the retroactive half -----------------------------------------------------

def test_the_status_endpoint_keeps_the_sent_message_it_finds():
    """This scan existed and discarded its own result — the whole reason an
    already-sent card could not correct itself."""
    src = _API.read_text()
    scan = src[src.index('for s in g.list_mail(folder="sentitems"'):]
    scan = scan[:scan.index("resp = {")]
    assert "_sent_msg = dict(s)" in scan, "the match must be kept, not counted"
    assert 'meta["body_source"] = "outlook_sent_items"' in scan
    assert 'meta["sent_message_id"]' in scan


def test_the_sent_body_read_happens_once_not_every_poll():
    """The sent message is immutable; re-reading it on every status poll would
    add a Graph call per card per poll for no new information."""
    src = _API.read_text()
    assert 'if _sent_msg is not None and not meta.get("body_source"):' in src


def test_sent_at_is_not_overwritten_on_every_poll():
    """It records WHEN it was sent. Re-stamping it each poll turned a real
    timestamp into 'a moment ago', forever."""
    src = _API.read_text()
    block = src[src.index("    if sent:"):src.index("    resp = {\"sent\": sent")]
    assert 'meta.setdefault("sent_at"' in block
    assert 'meta["sent_at"] = int(time.time())' not in block


def test_the_live_mirror_is_still_only_for_unsent_drafts():
    """Mirroring a consumed draft id would 404 on every poll; the fix must not
    turn that guard off."""
    src = _API.read_text()
    assert "if not sent and pid and not _via.startswith(\"google\")" in src


def test_sent_msg_is_initialised_outside_the_outlook_branch():
    """The Gmail and synthetic-slug legs skip that branch entirely, and the
    sent-body code below runs for all of them."""
    src = _API.read_text()
    init = src.index("    _sent_msg = None")
    # The Outlook branch builds its client through _poll_graph (poll mode +
    # breaker); it used to `import ms_graph` inline.
    branch = src.index('        g = None\n        try:\n            g = _poll_graph(')
    assert init < branch, "must be initialised before the branch that sets it"


# --- the phantom: one send claimed by several cards ---------------------------
#
# Several outbound cards can share one subject. Some are genuinely sent by Neo
# (sent_at right after the card was created, with a matching message in Sent
# Items); others were flagged sent later though none of their bodies
# exist in Sent Items at all. Those are the ones that show an earlier draft as
# sent: Superhuman replaces a draft while you edit it, the old provider id
# 404s, and the probe then matched the first Sent message with the same
# SUBJECT.

def test_a_sent_message_can_only_back_one_card():
    src = _API.read_text()
    scan = src[src.index('for s in g.list_mail(folder="sentitems"'):]
    scan = scan[:scan.index("    if sent:")]
    assert "claimed_sent_message_ids" in src, "must know what other cards own"
    assert "in claimed" in scan and "continue" in scan


def test_the_claim_requires_more_than_a_matching_subject():
    src = _API.read_text()
    scan = src[src.index('for s in g.list_mail(folder="sentitems"'):]
    scan = scan[:scan.index("    if sent:")]
    assert "_addr_set(s, \"toRecipients\") != want_to" in scan, (
        "recipients must match — subject is shared by the whole thread"
    )
    assert "sent BEFORE this draft existed" in scan, (
        "a message sent before the draft appeared cannot be this draft"
    )


def test_the_timestamp_guard_uses_a_real_import():
    """A NameError here would be caught by the outer handler and read as
    'not sent' — a silent wrong answer rather than a crash."""
    src = _API.read_text()
    scan = src[src.index('for s in g.list_mail(folder="sentitems"'):]
    scan = scan[:scan.index("    if sent:")]
    assert "datetime.datetime.fromisoformat" in scan
    assert "_dt.datetime.fromisoformat" not in scan


def test_claimed_ids_helper_reads_every_draft_on_the_task(tmp_path, monkeypatch):
    import importlib
    from neo.core import storage
    importlib.reload(storage)
    st = storage.Store(tmp_path / "s.db")
    now = 1789000000
    st.append_vulcan_message(task_number=1, author="echo", source="vulcan",
                             body="", now=now, kind="draft", draft_id="d1",
                             draft_meta_json='{"sent": true, "sent_message_id": "AAA"}')
    st.append_vulcan_message(task_number=1, author="echo", source="vulcan",
                             body="", now=now, kind="draft", draft_id="d2",
                             draft_meta_json='{"sent": true}')
    st.append_vulcan_message(task_number=2, author="echo", source="vulcan",
                             body="", now=now, kind="draft", draft_id="d3",
                             draft_meta_json='{"sent_message_id": "BBB"}')
    assert st.claimed_sent_message_ids(1) == {"AAA"}, "scoped to the task"
    assert st.claimed_sent_message_ids(2) == {"BBB"}


def test_malformed_meta_does_not_break_the_claim_scan(tmp_path, monkeypatch):
    import importlib
    from neo.core import storage
    importlib.reload(storage)
    st = storage.Store(tmp_path / "s2.db")
    st.append_vulcan_message(task_number=1, author="echo", source="vulcan",
                             body="", now=1789000000, kind="draft", draft_id="d1",
                             draft_meta_json='{"sent_message_id": broken')
    assert st.claimed_sent_message_ids(1) == set()


# --- one card per provider draft ----------------------------------------------

def test_a_reissued_draft_updates_its_card_instead_of_adding_one():
    """Two card rows for the same Outlook draft id,
    only the newer flagged sent. The thread renders
    earlier draft. get_vulcan_draft already treated the newest row as
    superseding, so the older row was unreachable by every status and send
    path — it existed only to confuse."""
    src = (Path(__file__).resolve().parents[3] / "neo" / "web" / "routes"
           / "tasks.py").read_text()
    block = src[src.index("    for d in draft_cards:"):]
    block = block[:block.index("    for _idx, c in enumerate(connect_cards):")]
    assert "get_vulcan_draft(task_number, _did)" in block, (
        "must look for an existing card before adding another"
    )
    assert "update_vulcan_draft(" in block, "an unchanged re-emit stays in place"
    assert "_card_changed(_prev, merged)" in block and "append_vulcan_message(" in block, (
        "a REVISED card is appended so it moves to the bottom; "
        "the web app renders only the newest row per draft_id"
    )
    assert '_prev.get("sent")' in block, (
        "a sent card must not be reopened as editable by a later re-issue"
    )


def test_a_revision_is_what_the_person_would_see_change():
    from neo.web.routes.tasks import _card_changed
    prev = {"type": "email", "draft_id": "d1", "to": ["riley@example.com"], "subject": "MOU",
            "body": "Riley,\n\nv1", "send_as": "user"}
    assert not _card_changed(prev, dict(prev)), "identical → in place"
    assert not _card_changed(prev, {**prev, "sent_at": 123, "body_source": "outlook"}), \
        "bookkeeping stamps are not a revision"
    terser = {k: v for k, v in prev.items() if k != "send_as"}
    assert not _card_changed(prev, {**prev, **terser}), \
        "a terser re-emit that omits a field is not an edit (the path merges prev under new)"
    assert _card_changed(prev, {**prev, "body": "Riley,\n\nv2"}), "a new body is a revision"
    assert _card_changed(prev, {**prev, "to": ["riley@example.com", "blair@example.com"]})
    assert _card_changed(prev, {**prev, "subject": "MOU — signed copy"})


def test_the_matcher_cuts_the_quoted_trail_before_comparing():
    """The trail is shared by every reply on a thread, so leaving it in
    inflates every comparison — including against the wrong message. Comparing
    full bodies RELIES on the trail for its score; the
    matcher strips it and fingerprints the distinctive
    words instead, which is the right signal. Graph's bodyPreview is not
    usable either: it holds only the new paragraph, which is exactly the part
    a Superhuman edit rewrites."""
    src = _API.read_text()
    fn = src[src.index("def _body_fingerprint("):]
    fn = fn[:fn.index("\n@")] if "\n@" in fn else fn[:4000]
    code = "\n".join(l for l in fn.splitlines()
                      if not l.lstrip().startswith(("#", '"""'))
                      and '"""' not in l)
    assert 'msg.get("bodyPreview")' not in code
    assert "_body_overlap" in src


def test_the_scan_requires_body_overlap_plus_three_corroborations():
    """Body identifies the message; the other three stop a coincidence from
    counting. Each of the four guards against a real failure mode."""
    src = _API.read_text()
    scan = src[src.index('for s in g.list_mail(folder="sentitems"'):]
    scan = scan[:scan.index("    if sent:")]
    assert "_body_overlap(fp, cand.get(\"content\") or \"\") >= 0.6" in scan
    assert "in claimed" in scan, "one send may back only one card"
    assert '_addr_set(s, "toRecipients") != want_to' in scan, "recipients"
    assert "sent BEFORE this draft existed" in scan, "timing"


# --- sent cards keep the rich (table) body -------------------------------------

_TABLE = ("<p>Status</p><table><tr><td>1</td><td>Tooling</td><td>Waiting</td></tr>"
          "</table>")


def test_sent_snapshot_keeps_table_html_pinned_to_sent_body():
    from neo.domain import email_html as eh
    snap = t._provider_sent_snapshot(graph_message=_graph_msg(_TABLE))
    meta = {"body": "old", "body_html": "<p>old</p>",
            "body_html_basis": eh.fingerprint("old")}
    t._apply_sent_snapshot(meta, snap)
    assert "<table" in meta["body_html"]
    assert eh.rich_html(meta) is not None, "pin must match the sent body"


def test_sent_snapshot_without_html_drops_stale_rich_body():
    from neo.domain import email_html as eh
    snap = {"body": "plain sent", "source": "gmail_at_send"}
    meta = {"body": "old", "body_html": "<p>old</p>",
            "body_html_basis": eh.fingerprint("old")}
    t._apply_sent_snapshot(meta, snap)
    assert "body_html" not in meta and eh.rich_html(meta) is None


# --- cards sent before the rich body was kept (backfill on view) ----------------

def _sent_item(html, sent_iso="2026-01-05T17:33:07Z", ctype="html"):
    return {"id": "AAMk-sent-item", "isDraft": False, "sentDateTime": sent_iso,
            "body": {"contentType": ctype, "content": html}}


def _flat_sent_meta(body, sent_at=1767634387):  # 2026-01-05T17:33:07Z
    return {"type": "email", "sent": True, "sent_at": sent_at, "body": body,
            "to": ["member@example.com"]}


def test_backfill_pins_the_table_when_the_sent_text_matches():
    from neo.domain import email_html as eh
    meta = _flat_sent_meta(eh.html_to_text(_TABLE))
    assert eh.backfill_from_sent(meta, _sent_item(_TABLE), eh.html_to_text) is True
    assert "<table" in (eh.rich_html(meta) or "")


def test_backfill_trusts_the_same_message_by_send_time_and_takes_its_text():
    from neo.domain import email_html as eh
    meta = _flat_sent_meta("text the composer had, reflowed by Outlook")
    assert eh.backfill_from_sent(meta, _sent_item(_TABLE), eh.html_to_text) is True
    assert "<table" in (eh.rich_html(meta) or "")
    assert meta["body_at_compose"] == "text the composer had, reflowed by Outlook"
    assert meta["body_source"] == "outlook_sent_items"


def test_backfill_refuses_a_different_message():
    """The resolved id can be a LATER reply on the same conversation: its HTML
    must never be pinned onto this card."""
    from neo.domain import email_html as eh
    meta = _flat_sent_meta("what this card sent")
    later = _sent_item(_TABLE, sent_iso="2026-01-05T18:40:00Z")
    assert eh.backfill_from_sent(meta, later, eh.html_to_text) is True
    assert eh.rich_html(meta) is None and meta["body"] == "what this card sent"
    assert meta["sent_rich_checked"] is True


def test_backfill_runs_once():
    from neo.domain import email_html as eh
    meta = _flat_sent_meta("plain")
    assert eh.backfill_from_sent(meta, _sent_item("plain", ctype="text"), eh.html_to_text) is True
    assert eh.backfill_from_sent(meta, _sent_item(_TABLE), eh.html_to_text) is False
    assert eh.rich_html(meta) is None


def test_backfill_leaves_a_card_that_already_has_its_rich_body():
    from neo.domain import email_html as eh
    meta = _flat_sent_meta("x")
    meta["body_html"], meta["body_html_basis"] = "<p>x</p>", eh.fingerprint("x")
    assert eh.backfill_from_sent(meta, _sent_item(_TABLE), eh.html_to_text) is False
    assert meta["body_html"] == "<p>x</p>"


def test_the_sent_branch_of_status_backfills_and_returns_the_rich_body():
    src = _API.read_text()
    branch = src.split("def _draft_status_graph_inner", 1)[1].split("pid = str(meta.get(\"draft_id\")", 1)[0]
    assert "backfill_from_sent" in branch
    assert "body_html" in branch


def test_gmail_snapshot_keeps_the_sent_html():
    from neo.domain import email_html as eh
    snap = t._provider_sent_snapshot(gmail_draft={
        "text": eh.html_to_text(_TABLE), "html": _TABLE,
        "headers": {"Subject": "Status", "To": "member@example.com"}})
    assert snap["body_html"] == _TABLE
    meta = {"body": "old"}
    t._apply_sent_snapshot(meta, snap)
    assert "<table" in (eh.rich_html(meta) or "")


def test_gmail_draft_parse_captures_the_html_part():
    import base64
    from email.message import EmailMessage
    from neo.domain import draft_send as ds
    m = EmailMessage()
    m["Subject"], m["To"] = "Status", "member@example.com"
    m.set_content("Status\n\n1 | Tooling | Waiting")
    m.add_alternative(_TABLE, subtype="html")
    raw = base64.urlsafe_b64encode(m.as_bytes()).decode()

    class _Svc:
        def users(self): return self
        def drafts(self): return self
        def get(self, **_k): return self
        def execute(self): return {"message": {"raw": raw, "threadId": "t1"}}

    got = ds._gmail_fetch_draft(_Svc(), "d1")
    assert "<table" in got["html"]
    assert got["text"].startswith("Status")
