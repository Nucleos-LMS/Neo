"""A held reply is kept only while something still needs it.

``pending_approvals.held_reply`` is the text Neo would NOT send without a
person's yes. It is needed until the row is denied, or until the approved
reply has actually been posted; after that it is only a copy lying around.
"""
from __future__ import annotations

import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(ROOT))

from neo.core import storage  # noqa: E402

TEXT = "the renewal is $1.2M"


@pytest.fixture()
def st(tmp_path):
    return storage.Store(tmp_path / "state.db")


def _hold(st, rid="r1", now=100):
    st.create_pending_approval(
        request_id=rid, channel_id="C1", thread_ts="1.1", requester_id="U1",
        owner_id="U2", request_text="how much?", held_reply=TEXT, now=now,
        surface="slack", post_ctx_json='{"channel": "C1"}', task_number=7)


def _text(st, rid="r1"):
    return st.get_pending_approval(rid)["held_reply"]


def test_pending_keeps_the_text(st):
    _hold(st)
    assert _text(st) == TEXT


def test_denying_clears_the_text_at_once(st):
    _hold(st)
    assert st.resolve_pending_approval("r1", "denied", "link", 200)
    row = st.get_pending_approval("r1")
    assert row["held_reply"] == ""
    # everything the refusal needs, and the record of who decided, stays
    assert (row["status"], row["resolved_by"], row["resolved_at"]) == ("denied", "link", 200)
    assert row["request_text"] == "how much?" and row["post_ctx_json"]


def test_approval_keeps_the_text_until_it_is_posted(st):
    """A failed post is retried from this row, so approving must not clear it."""
    _hold(st)
    st.resolve_pending_approval("r1", "approved", "link", 200)
    assert [r["held_reply"] for r in st.list_resolved_unposted_approvals()] == [TEXT]
    st.mark_approval_posted("r1")
    row = st.get_pending_approval("r1")
    assert row["held_reply"] == "" and row["status"] == "posted"


def test_a_late_deny_cannot_blank_an_approved_reply(st):
    _hold(st)
    st.resolve_pending_approval("r1", "approved", "link", 200)
    assert st.resolve_pending_approval("r1", "denied", "link", 201) is False
    assert _text(st) == TEXT


def test_hourly_cleanup_clears_rows_decided_before_this_change(st):
    for rid in ("denied", "posted", "approved", "pending"):
        _hold(st, rid, now=100)
    with st._conn() as c:      # as the old code left them: decided, text kept
        for rid in ("denied", "posted", "approved"):
            c.execute("UPDATE pending_approvals SET status=? WHERE request_id=?", (rid, rid))
    assert st.expire_old_pending_approvals(50) == 0    # still counts expiries only
    assert {r: _text(st, r) for r in ("denied", "posted", "approved", "pending")} == {
        "denied": "", "posted": "", "approved": TEXT, "pending": TEXT}
