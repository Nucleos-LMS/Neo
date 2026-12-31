"""The task-list ring means "this thread is waiting on YOU" — not "unread".

A thread must not wear the hollow blue ring while nothing in it wants
anything from the user.

Two separate causes, both pinned here:

  1. ``newest_messages`` took the newest ROW, with no kind filter. So a
     ``progress`` stamp ("⏳ Working — using Bash"), an empty ``draft`` card
     row and a ``reminder`` tick each counted as "a new message from someone
     else" and lit the ring on threads nobody had spoken in. Watcher
     threads rang this way, off ``progress`` rows alone.

  2. Even restricted to real messages, *unread* is the wrong claim. Neo
     narrates mid-turn ("Now signing in with the credential you saved"), and a
     run you simply have not opened yet is unread while needing nothing.

So the ring is now driven by ``needs_you``: a card in the thread still
awaiting a tap. A prose-question heuristic was tried and rejected — see
``test_the_ring_is_structural_not_a_prose_guess``.
"""
from __future__ import annotations

import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[3]))

from neo.core import storage  # noqa: E402
from neo.web.routes.api import _card_is_pending  # noqa: E402

NOW = 1_759_700_000


def _store(tmp_path):
    return storage.Store(tmp_path / "state.db")


def _msg(s, tn, **kw):
    kw.setdefault("author", "echo")
    kw.setdefault("source", "web")
    return s.append_vulcan_message(task_number=tn, now=NOW, **kw)


def _needs_you(s, tn) -> bool:
    """The exact rule api_tasks applies, over a real store."""
    for row in s.newest_cards([tn]).get(tn, ()):
        meta = json.loads(row["draft_meta_json"] or "{}")
        if not isinstance(meta, dict):
            meta = {}
        if _card_is_pending(row["kind"], meta, row["confirmed"]):
            return True
    return False


# --------------------------------------------------------------------------
# 1. newest_messages ignores everything that is not a real message
# --------------------------------------------------------------------------

def test_progress_stamp_is_not_a_new_message(tmp_path):
    s = _store(tmp_path)
    real = _msg(s, 3087, body="Here is the standup brief.")
    _msg(s, 3087, kind="progress", body="⏳ Working — using Bash")
    assert s.newest_messages([3087])[3087]["id"] == real


def test_empty_card_row_is_not_a_new_message(tmp_path):
    s = _store(tmp_path)
    real = _msg(s, 3091, body="The build pane is live.")
    _msg(s, 3091, kind="draft", body="", draft_id="selfmod--x",
         draft_meta_json=json.dumps({"type": "selfmod"}))
    assert s.newest_messages([3091])[3091]["id"] == real


def test_reminder_tick_is_not_a_new_message(tmp_path):
    s = _store(tmp_path)
    real = _msg(s, 3097, body="Sweep done.")
    _msg(s, 3097, author="reminder", body="HUB SWEEP: check all threads")
    assert s.newest_messages([3097])[3097]["id"] == real


def test_a_thread_with_only_non_message_rows_is_absent(tmp_path):
    s = _store(tmp_path)
    _msg(s, 7, kind="progress", body="Working")
    assert s.newest_messages([7]) == {}


def test_a_real_message_still_counts(tmp_path):
    s = _store(tmp_path)
    mid = _msg(s, 8, body="Here's what I found.")
    got = s.newest_messages([8])[8]
    assert got["id"] == mid and got["author"] == "echo"


# --------------------------------------------------------------------------
# 2. newest_cards — newest row per card identity, batched
# --------------------------------------------------------------------------

def test_newest_cards_keeps_only_the_newest_row_per_draft(tmp_path):
    s = _store(tmp_path)
    _msg(s, 10, kind="draft", draft_id="d1",
         draft_meta_json=json.dumps({"type": "email"}))
    _msg(s, 10, kind="draft", draft_id="d1",
         draft_meta_json=json.dumps({"type": "email", "sent": True}))
    rows = s.newest_cards([10])[10]
    assert len(rows) == 1
    assert json.loads(rows[0]["draft_meta_json"])["sent"] is True


def test_newest_cards_separates_tasks_and_kinds(tmp_path):
    s = _store(tmp_path)
    _msg(s, 10, kind="draft", draft_id="d1", draft_meta_json="{}")
    _msg(s, 10, kind="connect", draft_id="connect-readai", draft_meta_json="{}")
    _msg(s, 11, kind="secret", draft_id="acme-login", draft_meta_json="{}")
    _msg(s, 11, body="just prose")
    got = s.newest_cards([10, 11])
    assert {r["kind"] for r in got[10]} == {"draft", "connect"}
    assert {r["kind"] for r in got[11]} == {"secret"}


def test_newest_cards_is_empty_for_a_thread_of_pure_prose(tmp_path):
    s = _store(tmp_path)
    _msg(s, 12, body="All done.")
    assert s.newest_cards([12]) == {}


def test_newest_cards_handles_no_tasks(tmp_path):
    assert _store(tmp_path).newest_cards([]) == {}


# --------------------------------------------------------------------------
# 3. the ring itself
# --------------------------------------------------------------------------

def test_a_pending_card_needs_you(tmp_path):
    s = _store(tmp_path)
    _msg(s, 12, body="Pickup is confirmed.")
    _msg(s, 12, kind="secret", draft_id="acme-login-12", draft_meta_json="{}")
    assert _needs_you(s, 12)


def test_a_confirmed_card_does_not_need_you(tmp_path):
    # The user saved a login, so confirmed=1 and the
    # thread must stop ringing even though the card row is the newest row.
    s = _store(tmp_path)
    _msg(s, 12, kind="secret", draft_id="acme-login-12", draft_meta_json="{}")
    assert s.confirm_vulcan_secret(12, "acme-login-12")
    assert not _needs_you(s, 12)


def test_a_settled_cart_does_not_need_you(tmp_path):
    s = _store(tmp_path)
    _msg(s, 13, body="Cart is ready.")
    _msg(s, 13, kind="draft", draft_id="cart-amazon",
         draft_meta_json=json.dumps({"type": "cart", "status": "ordered"}))
    assert not _needs_you(s, 13)


def test_a_watcher_thread_that_only_moved_does_not_need_you(tmp_path):
    # Hourly watchers whose newest rows are progress stamps are the most
    # frequent false rings.
    s = _store(tmp_path)
    _msg(s, 14, body="Still quiet — no reply from Blair or Casey.")
    _msg(s, 14, kind="progress", body="⏳ Working — using Bash")
    assert not _needs_you(s, 14)


def test_the_ring_is_structural_not_a_prose_guess(tmp_path):
    """A finished thread whose last message merely CONTAINS a question mark
    does not ring.

    Deriving "is this waiting on me?" from prose was tried and dropped: a
    closing-paragraph question-mark scan still missed the thread that really
    was waiting (it asked which option to take, then closed with a
    sources block) while lighting every meeting prep brief that happened to
    quote a question. The under-flag is deliberate — see the comment in
    api_tasks."""
    s = _store(tmp_path)
    _msg(s, 15, body="**Ask where this plan stands?** It has slipped a weekend.")
    assert not _needs_you(s, 15)
