"""Author fidelity: a human's words must be reported as THAT human's.

Live bug (a web group task with eight participants):
Casey Example posted "I have retriggered ... it should pass now" and Neo replied
that **Alex** had retriggered it. The shared context builder flattened every
non-Neo author to the literal "Alex" — correct while Neo had one user, a
misattribution the moment a task has two.

Three seams are pinned here:

  * ``_build_context_prompt`` — the one place every cold web/email/Teams turn
    gets its memory — renders each author's real name and names the LATEST
    sender in the trailing scaffold marker;
  * ``neo_aggregator.clean_user_text`` and ``reconcile._norm`` — the marker's
    PARSERS — still find it now that it carries a name. The DB is full of rows
    written with the legacy ``Latest message from Alex:`` literal, so both
    forms must parse or old turns stop cleaning and stop deduping.
"""
from __future__ import annotations
from neo.web.tests.conftest import LEGACY_SINGLE_USER_LABEL

from neo.core.legacy_names import LEGACY_PRIMARY_AUTHOR
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent.parent.parent
for p in (str(REPO_ROOT),):
    if p not in sys.path:
        sys.path.insert(0, p)

from neo.web import neo_aggregator  # noqa: E402
from neo.web import reconcile  # noqa: E402


# --------------------------------------------------------------------------- #
# the marker's parsers                                                         #
# --------------------------------------------------------------------------- #

def test_clean_user_text_reads_the_legacy_and_the_named_marker():
    legacy = "Prior thread history:\nEcho: hi\n---\nLatest message from Alex:\nship it"
    named = ("Prior thread history:\nEcho: hi\n---\n"
             "Latest message from Casey Example:\nI have retriggered it")
    assert neo_aggregator.clean_user_text(legacy) == "ship it"
    assert neo_aggregator.clean_user_text(named) == "I have retriggered it"


def test_clean_user_text_takes_the_last_of_several_markers():
    """A continuation prompt can carry more than one block; the real ask is
    whatever follows the LAST marker, whichever name it wears."""
    text = (
        "Latest message from Alex:\nthe old ask\n\n"
        "Context from the prior thread:\nblah\n"
        "---\nLatest message from Blair Example:\nthe real ask"
    )
    assert neo_aggregator.clean_user_text(text) == "the real ask"


def test_clean_user_text_leaves_an_unmarked_body_alone():
    assert neo_aggregator.clean_user_text("  just a message  ") == "just a message"
    assert neo_aggregator.clean_user_text(None) == ""
    # A name longer than the marker's 80-char budget is not a marker.
    runaway = f"Latest message from {'N' * 200}:\nbody"
    assert neo_aggregator.clean_user_text(runaway) == runaway


def test_norm_dedups_a_named_marker_against_its_bare_body():
    """The dedup key drops the scaffold. If the NAMED marker stopped being
    stripped, every scaffolded Slack turn would stop matching its bare copy
    and reconcile would double the thread."""
    bare = "I have retriggered it"
    named = ("Prior thread history:\nEcho: ok\n---\n"
             "Latest message from Casey Example:\nI have retriggered it")
    legacy = "Prior thread history:\nEcho: ok\n---\nLatest message from Alex:\nI have retriggered it"
    assert reconcile._norm(named) == reconcile._norm(bare)
    assert reconcile._norm(legacy) == reconcile._norm(bare)


# --------------------------------------------------------------------------- #
# the cold prompt                                                              #
# --------------------------------------------------------------------------- #

class _GroupStore:
    """Enough store for _build_context_prompt, with a user table to resolve
    author emails into display names (the real Store exposes get_user)."""

    def __init__(self, rows, users=None):
        self._rows = rows
        self._users = users or {}

    def list_vulcan_messages(self, task_number, **kw):
        return list(self._rows)

    def get_user(self, email):
        return self._users.get((email or "").lower())

    def get_thread_summary(self, key):
        return None

    def set_thread_summary(self, *a, **kw):
        pass


def _group_rows():
    return [
        {"kind": "message", "author": "alex@example.com",
         "body": "the pipeline is red again"},
        {"kind": "message", "author": "echo", "body": "looking"},
        {"kind": "message", "author": "blair@example.com",
         "body": "I opened a ticket"},
        {"kind": "message", "author": "casey.example@example.com",
         "body": "I have retriggered it, it should pass now"},
    ]


_USERS = {
    "alex@example.com": {"name": "Alex Example"},
    "blair@example.com": {"name": "Blair Example"},
    "casey.example@example.com": {"name": "Casey Example"},
}


def test_cold_prompt_names_every_real_participant():
    from neo.web.routes import tasks as tasks_mod

    out = tasks_mod._build_context_prompt(
        _GroupStore(_group_rows(), _USERS), 3128, "who retriggered it?")
    assert "Blair Example: I opened a ticket" in out
    assert "Casey Example: I have retriggered it" in out
    assert "Alex Example: the pipeline is red again" in out
    assert "Echo: looking" in out
    # The misattribution itself: nobody else's words may be stamped "Alex:".
    assert "Alex: I have retriggered it" not in out
    assert "Alex: I opened a ticket" not in out


def test_cold_prompt_marker_names_the_newest_human_sender():
    from neo.web.routes import tasks as tasks_mod

    out = tasks_mod._build_context_prompt(
        _GroupStore(_group_rows(), _USERS), 3128, "who retriggered it?")
    assert "Latest message from Casey Example:\nwho retriggered it?" in out


def test_cold_prompt_marker_prefers_a_sender_the_caller_resolved():
    from neo.web.routes import tasks as tasks_mod

    out = tasks_mod._build_context_prompt(
        _GroupStore(_group_rows(), _USERS), 3128, "and the deploy?",
        "blair@example.com")
    assert "Latest message from Blair Example:\nand the deploy?" in out


def test_cold_prompt_falls_back_to_the_raw_author_when_unresolvable():
    """No user row for the author: the EMAIL is honest. Naming them Alex is
    the bug. (An unregistered author resolves to no display name at all.)"""
    from neo.web.routes import tasks as tasks_mod

    rows = [{"kind": "message", "author": "stranger@example.net", "body": "hi"}]
    out = tasks_mod._build_context_prompt(_GroupStore(rows, _USERS), 1, "ok?")
    assert "stranger@example.net: hi" in out
    assert "Latest message from stranger@example.net:" in out


def test_cold_prompt_keeps_legacy_single_user_rows_reading_as_primary(
    legacy_single_user_primary,
):
    """Rows that predate real authors carry the legacy author label and have no user row. They
    must keep rendering the primary's first name, not the bare primary email."""
    from neo.web.routes import tasks as tasks_mod

    rows = [
        {"kind": "message", "author": LEGACY_PRIMARY_AUTHOR, "body": "ORIGINAL SPEC: keep the themes"},
        {"kind": "message", "author": "echo", "body": "on it"},
    ]
    out = tasks_mod._build_context_prompt(_GroupStore(rows, {}), 7, "what next?")
    assert f"{LEGACY_SINGLE_USER_LABEL}: ORIGINAL SPEC: keep the themes" in out
    assert f"Latest message from {LEGACY_SINGLE_USER_LABEL}:\nwhat next?" in out
    assert legacy_single_user_primary not in out


def test_cold_prompt_drops_the_trailing_duplicate_for_any_human():
    """The latest message is usually ALSO the newest row. That trailing copy
    is dropped so the turn isn't fed twice — a check that used to key on the
    literal "Alex" and therefore only ever fired for one person."""
    from neo.web.routes import tasks as tasks_mod

    rows = _group_rows()
    latest = "I have retriggered it, it should pass now"
    out = tasks_mod._build_context_prompt(
        _GroupStore(rows, _USERS), 3128, latest)
    assert out.count(latest) == 1
    assert out.endswith(f"Latest message from Casey Example:\n{latest}")


def test_cold_prompt_survives_a_store_that_cannot_resolve_names():
    """Name resolution is additive — a store with no get_user costs display
    names, never the turn."""
    from neo.web.routes import tasks as tasks_mod

    class _NoUsers(_GroupStore):
        def get_user(self, email):
            raise RuntimeError("no user table")

    out = tasks_mod._build_context_prompt(
        _NoUsers(_group_rows()), 3128, "still answer me")
    assert out.strip().endswith("still answer me")
    assert "I opened a ticket" in out
