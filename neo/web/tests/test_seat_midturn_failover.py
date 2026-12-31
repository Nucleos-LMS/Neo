"""A seat dying mid-turn fails over to the org key — never 'say continue'.

The bug: a turn hit the claude.ai seat's usage limit AFTER beat lines had posted. `_finish_turn` only re-ran the turn on the
org key when NOTHING had been delivered, so the posted beats vetoed the
retry and the thread got the raw limit notice plus '— say "continue"'.

The decision is now the pure `_failed_turn_outcome`, pinned here: a parked
seat means re-run on the key whenever a retry is possible, beats or no
beats, and the spend-limit prose is never delivered as an answer.
"""
from __future__ import annotations

import pytest

from neo.web.neo_session import _SNAG_NOTE, _failed_turn_outcome

LIMIT_TEXT = (
    "You've hit your monthly spend limit. Your limit resets on December 1."
)


def test_seat_limit_with_posted_beats_still_fails_over():
    # THE regression: beats on screen must not veto the org-key retry.
    text, do_failover = _failed_turn_outcome(
        LIMIT_TEXT, partials_posted=3, seat_fell_over=True, can_failover=True,
    )
    assert do_failover is True
    assert text == ""  # the limit notice never reaches the thread


def test_seat_limit_with_nothing_posted_fails_over_blank():
    text, do_failover = _failed_turn_outcome(
        LIMIT_TEXT, partials_posted=0, seat_fell_over=True, can_failover=True,
    )
    assert do_failover is True
    assert text == ""


def test_seat_limit_without_retry_path_stays_blank_and_pending():
    # Superseded / unowned / no retry_kw: no failover, but the limit prose is
    # still not an answer — blank means pending, so the reaper retries on the
    # (already parked) seat's replacement, the org key.
    text, do_failover = _failed_turn_outcome(
        LIMIT_TEXT, partials_posted=2, seat_fell_over=True, can_failover=False,
    )
    assert do_failover is False
    assert text == ""


def test_real_streamed_answer_on_a_dead_seat_is_delivered_not_re_run():
    # Half an answer is still an answer (test_neo_session pins the session-
    # level version): re-running would post it twice. Only error prose or an
    # empty tail triggers the org-key re-run.
    text, do_failover = _failed_turn_outcome(
        "Here's part one.\n\nAnd part two.", partials_posted=0,
        seat_fell_over=True, can_failover=True,
    )
    assert do_failover is False
    assert text.startswith("Here's part one.")
    assert _SNAG_NOTE in text


def test_ordinary_mid_turn_death_keeps_streamed_text_and_snag_note():
    # one task's fix stands: a real partial answer is delivered with the honest
    # snag note, not blanked.
    text, do_failover = _failed_turn_outcome(
        "Here is most of the answer…", partials_posted=1,
        seat_fell_over=False, can_failover=True,
    )
    assert do_failover is False
    assert text.startswith("Here is most of the answer…")
    assert _SNAG_NOTE in text


def test_beats_posted_but_no_tail_text_still_gets_snag_note():
    text, do_failover = _failed_turn_outcome(
        "", partials_posted=2, seat_fell_over=False, can_failover=True,
    )
    assert do_failover is False
    assert text == _SNAG_NOTE


@pytest.mark.parametrize("err_text", [
    "Failed to authenticate with the CLI",
    "API Error: 500 upstream exploded",
    "unexpected: invalid authentication credentials for seat",
    LIMIT_TEXT,  # note_turn_meter threw → seat_fell_over False; still an error
])
def test_error_prose_without_beats_stays_pending(err_text):
    text, do_failover = _failed_turn_outcome(
        err_text, partials_posted=0, seat_fell_over=False, can_failover=True,
    )
    assert do_failover is False
    assert text == ""


@pytest.mark.parametrize("err_text", [
    "API Error: 500 upstream exploded",
    LIMIT_TEXT,
])
def test_error_prose_after_beats_delivers_only_the_snag_note(err_text):
    # Beats reached the thread, the tail is infra-error prose: the person gets
    # the snag note, never the raw error text.
    text, do_failover = _failed_turn_outcome(
        err_text, partials_posted=2, seat_fell_over=False, can_failover=True,
    )
    assert do_failover is False
    assert text == _SNAG_NOTE


def test_nothing_streamed_nothing_delivered():
    text, do_failover = _failed_turn_outcome(
        "", partials_posted=0, seat_fell_over=False, can_failover=True,
    )
    assert do_failover is False
    assert text == ""
