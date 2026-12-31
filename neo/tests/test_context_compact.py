"""F4 context compaction — the shaping primitives.

What these pin, in the order the design argues them:

  * FLAG OFF IS IDENTITY. Every function here returns its input untouched
    when ``ECHO_CONTEXT_COMPACT`` is unset, because that is the whole safety
    story at ship: prod behavior is unchanged until someone flips the flag.
  * Elision keeps the head (where the ask lives) and the tail (where
    conclusions and ids live), never touches the newest message, never
    touches the original ask, and refuses to cut through a card marker — a
    draft id sliced out of the model's memory of its own card is the
    failure, not a saving.
  * The PINNED block is built from STORE ROWS, never a model: ids and
    statuses are exact or they are worthless.
  * ``should_recycle`` is conservative in every unknown direction — an
    unreadable usage number never costs a warm session.
  * The external fold keeps the transcript API-VALID: assistant ``tool_calls``
    stubs and their matching ``tool_call_id``s survive, so folding can never
    turn a long turn into a 400.

Paths are relative to __file__ — never a hardcoded tree (the promotion gate
runs suites in a detached worktree).
"""
import json
import sys
from pathlib import Path

import pytest


from neo.core import context_compact as cc  # noqa: E402


@pytest.fixture
def on(monkeypatch):
    """Compaction ON for this test."""
    monkeypatch.setenv(cc.FLAG, "1")


@pytest.fixture(autouse=True)
def _flag_off_by_default(monkeypatch):
    monkeypatch.delenv(cc.FLAG, raising=False)


# ---- flags ---------------------------------------------------------------

def test_flag_defaults_off_and_reads_fresh(monkeypatch):
    assert cc.enabled() is False
    monkeypatch.setenv(cc.FLAG, "on")
    assert cc.enabled() is True       # re-read per call, no restart
    monkeypatch.setenv(cc.FLAG, "0")
    assert cc.enabled() is False


def test_thresholds_fall_back_on_garbage(monkeypatch):
    assert cc.compact_at_pct() == cc.DEFAULT_COMPACT_AT_PCT
    monkeypatch.setenv(cc.PCT_ENV, "75")
    assert cc.compact_at_pct() == 75.0
    monkeypatch.setenv(cc.PCT_ENV, "not-a-number")
    assert cc.compact_at_pct() == cc.DEFAULT_COMPACT_AT_PCT

    assert cc.external_budget_chars() == cc.DEFAULT_EXTERNAL_CTX_CHARS
    monkeypatch.setenv(cc.EXTERNAL_CHARS_ENV, "1000")
    assert cc.external_budget_chars() == 1000
    monkeypatch.setenv(cc.EXTERNAL_CHARS_ENV, "-5")   # nonsense → default
    assert cc.external_budget_chars() == cc.DEFAULT_EXTERNAL_CTX_CHARS


# ---- elision -------------------------------------------------------------

def test_elide_is_identity_with_flag_off():
    big = "x" * 50_000
    assert cc.elide_text(big) == big


def test_elide_keeps_head_and_tail_and_says_how_much_it_cut(on):
    body = "HEAD-MARKER" + ("x" * 50_000) + "TAIL-MARKER"
    out = cc.elide_text(body)
    assert out.startswith("HEAD-MARKER")
    assert out.endswith("TAIL-MARKER")
    assert len(out) < len(body)
    # head + tail are both fully present, and the cut is reported honestly
    cut = len(body) - cc.ELIDE_HEAD_CHARS - cc.ELIDE_TAIL_CHARS
    assert f"[… {cut} chars elided" in out
    assert body[:cc.ELIDE_HEAD_CHARS] in out
    assert body[-cc.ELIDE_TAIL_CHARS:] in out


def test_elide_leaves_short_messages_exactly_alone(on):
    body = "y" * (cc.ELIDE_MIN_CHARS - 1)
    assert cc.elide_text(body) == body
    assert cc.elide_text("") == ""


def test_elide_refuses_to_cut_through_a_card_marker(on):
    # A draft id living in the middle of a long message must survive WHOLE —
    # eliding it would strip the model's memory of a card it already emitted.
    body = ("a" * 10_000) + '[DRAFT_CARD: {"draft_id":"selfmod--x"}]' + ("b" * 10_000)
    assert cc.elide_text(body) == body


def test_elide_recents_protects_newest_and_optionally_oldest(on):
    def msg(tag):
        return {"author": "Alex", "text": tag + ("z" * 40_000)}

    msgs = [msg("FIRST"), msg("MIDDLE"), msg("LAST")]
    out = cc.elide_recents(msgs, protect_first=True)
    assert out[0] == msgs[0]          # original ask — untouched object
    assert out[2] == msgs[2]          # newest — untouched object
    assert len(out[1]["text"]) < len(msgs[1]["text"])
    # input is never mutated
    assert len(msgs[1]["text"]) == 40_000 + len("MIDDLE")

    # Without protect_first the oldest is fair game (it is not the ask then).
    out2 = cc.elide_recents(msgs)
    assert len(out2[0]["text"]) < len(msgs[0]["text"])
    assert out2[2] == msgs[2]


def test_elide_recents_identity_with_flag_off():
    msgs = [{"author": "Alex", "text": "q" * 50_000}, {"author": "Neo", "text": "ok"}]
    assert cc.elide_recents(msgs) is msgs


# ---- pinned block --------------------------------------------------------

def _card(cid, kind="draft", meta=None, confirmed=0):
    return {
        "kind": kind, "draft_id": cid, "confirmed": confirmed,
        "draft_meta_json": json.dumps(meta or {}),
    }


def test_pinned_block_empty_with_flag_off():
    assert cc.build_pinned_block([_card("d1")], original_ask="spec") == ""


def test_pinned_block_pins_the_ask_cards_and_what_awaits_a_tap(on):
    rows = [
        {"kind": "message", "body": "chatter"},
        _card("d1", meta={"type": "email", "sent": True}),
        _card("d2", meta={"type": "email"}),
        _card("d3", kind="secret", confirmed=1),
        _card("d4", meta={"type": "browser"}),      # a viewer, never an ask
    ]
    out = cc.build_pinned_block(rows, original_ask="KEEP THE THEMES")
    assert "KEEP THE THEMES" in out
    assert "- d1 (email) — sent" in out
    assert "- d2 (email) — pending" in out
    assert "- d3 (secret) — confirmed" in out
    assert "- d4 (browser) — informational" in out
    # only the genuinely-unanswered card is named as awaiting a tap
    assert "STILL AWAITING A TAP: d2" in out
    assert "NOTES.md" in out


def test_pinned_block_keeps_only_the_newest_row_per_card_id(on):
    rows = [
        _card("d1", meta={"type": "email"}),
        _card("d1", meta={"type": "email", "sent": True}),   # same card, later
    ]
    out = cc.build_pinned_block(rows)
    assert "- d1 (email) — sent" in out
    assert "pending" not in out


def test_pinned_block_caps_a_runaway_original_ask(on):
    out = cc.build_pinned_block([], original_ask="A" * 10_000)
    assert "original ask truncated" in out
    assert len(out) < 4_000


def test_pinned_block_survives_garbage_rows(on):
    rows = [_card("d1"), {"kind": "draft", "draft_id": "d2",
                          "draft_meta_json": "{not json"}]
    out = cc.build_pinned_block(rows)
    assert "- d1" in out and "- d2" in out     # unreadable meta → still pinned


def test_pinned_block_is_empty_when_there_is_nothing_exact_to_say(on):
    assert cc.build_pinned_block([], notes_pointer=False) == ""


def test_card_status_matches_the_settled_vocabulary():
    # Mirrors neo.web.routes.api._card_is_pending: anything but "pending" is
    # settled and must not be re-offered to the model as an open ask.
    assert cc.card_status("draft", {}, 0) == "pending"
    assert cc.card_status("draft", {}, 1) == "confirmed"
    assert cc.card_status("draft", {"sent": True}, 0) == "sent"
    assert cc.card_status("draft", {"dismissed": True}, 0) == "dismissed"
    assert cc.card_status("draft", {"superseded_by": "d9"}, 0) == "superseded"
    assert cc.card_status("draft", {"booked": True}, 0) == "booked"
    assert cc.card_status("draft", {"status": "ordered"}, 0) == "ordered"
    assert cc.card_status("draft", {"type": "app"}, 0) == "informational"
    assert cc.card_status("draft", None, 0) == "pending"


# ---- recycle predicate ---------------------------------------------------

def test_recycle_needs_the_flag(monkeypatch):
    assert cc.should_recycle(state="idle", owners=0, current=None, pct=99.0) is False


@pytest.mark.parametrize(
    "state,owners,current,pct,want",
    [
        ("idle",      0, None,   90.0, True),    # the only yes
        ("idle",      0, None,   60.0, True),    # exactly at the threshold
        ("idle",      0, None,   59.9, False),   # under it
        ("streaming", 0, None,   90.0, False),   # mid-turn
        ("idle",      1, None,   90.0, False),   # a turn is queued
        ("idle",      0, object(), 90.0, False),  # a turn is streaming
        ("idle",      0, None,   None, False),   # usage unknown → fail open
    ],
)
def test_recycle_matrix(on, state, owners, current, pct, want):
    assert cc.should_recycle(
        state=state, owners=owners, current=current, pct=pct,
    ) is want


def test_recycle_honors_an_explicit_threshold(on):
    assert cc.should_recycle(state="idle", owners=0, current=None,
                             pct=70.0, threshold=80.0) is False
    assert cc.should_recycle(state="idle", owners=0, current=None,
                             pct=70.0, threshold=50.0) is True


def test_recycle_rejects_an_unparseable_usage_number(on):
    assert cc.should_recycle(state="idle", owners=0, current=None,
                             pct="lots") is False


# ---- external fold -------------------------------------------------------

def _transcript(exchanges: int, tool_chars: int = 5_000) -> list[dict]:
    """[system, user] + N (assistant-with-tool_call, tool-result) pairs."""
    msgs: list[dict] = [
        {"role": "system", "content": "SYSTEM RULES"},
        {"role": "user", "content": "THE ORIGINAL ASK"},
    ]
    for i in range(exchanges):
        msgs.append({
            "role": "assistant", "content": None,
            "tool_calls": [{
                "id": f"call_{i}", "type": "function",
                "function": {"name": "bash", "arguments": "{}"},
            }],
        })
        msgs.append({
            "role": "tool", "tool_call_id": f"call_{i}",
            "content": f"exit=0\n" + ("o" * tool_chars),
        })
    return msgs


def test_fold_is_identity_with_flag_off():
    msgs = _transcript(35)
    out, folded = cc.fold_external_messages(msgs, budget=100)
    assert out is msgs and folded == 0


def test_fold_is_identity_under_budget(on):
    msgs = _transcript(3)
    out, folded = cc.fold_external_messages(msgs, budget=10_000_000)
    assert out is msgs and folded == 0


def test_fold_trims_oldest_tool_results_to_fit(on):
    msgs = _transcript(35)
    before = cc.rendered_size(msgs)
    out, folded = cc.fold_external_messages(msgs, budget=before // 2)
    assert folded > 0
    assert cc.rendered_size(out) <= before // 2
    # oldest tool result folded, newest untouched
    assert "elided to fit the context budget" in out[3]["content"]
    assert out[-1]["content"] == msgs[-1]["content"]
    # the input list is not mutated
    assert "elided" not in msgs[3]["content"]


def test_fold_never_touches_system_user_or_assistant_stubs(on):
    msgs = _transcript(35)
    out, folded = cc.fold_external_messages(msgs, budget=1_000)
    assert folded > 0
    assert out[0] == msgs[0]            # system rules
    assert out[1] == msgs[1]            # the original ask
    for i, m in enumerate(out):
        if (m.get("role") or "") == "assistant":
            assert m == msgs[i]         # tool_calls stubs byte-identical


def test_fold_keeps_the_payload_api_valid(on):
    msgs = _transcript(35)
    out, _ = cc.fold_external_messages(msgs, budget=1_000)
    # every tool_call_id announced by an assistant still has exactly one
    # tool message answering it, and every tool message still has content
    announced = [c["id"] for m in out if m.get("tool_calls")
                 for c in m["tool_calls"]]
    answered = [m["tool_call_id"] for m in out if m.get("role") == "tool"]
    assert announced == answered
    assert all(str(m.get("content") or "").strip()
               for m in out if m.get("role") == "tool")
    json.dumps(out)  # serializes


def test_fold_preserves_the_exit_code(on):
    msgs = _transcript(35)
    out, _ = cc.fold_external_messages(msgs, budget=1_000)
    assert "(exit=0)" in out[3]["content"]


def test_fold_protects_the_last_exchanges(on):
    msgs = _transcript(35)
    out, _ = cc.fold_external_messages(msgs, budget=1)   # fold all it may
    protected = cc.EXTERNAL_PROTECT_EXCHANGES * 2        # assistant + tool each
    for m, orig in zip(out[-protected:], msgs[-protected:]):
        assert m == orig


def test_fold_skips_results_already_smaller_than_the_marker(on):
    msgs = _transcript(35, tool_chars=1)
    out, folded = cc.fold_external_messages(msgs, budget=1)
    # nothing to win here — folding a 7-char result into a 70-char marker
    # would make the transcript BIGGER
    assert folded == 0
    assert out == msgs
