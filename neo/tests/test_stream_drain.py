"""Incident table-tests for THE stream-drain policy (stream_drain.py).

Each production reply-eating incident is a permanent row here. If a policy
change breaks one of these shapes, this file — not Alex — finds out.
"""
import sys
from pathlib import Path


from neo.core.stream_drain import TurnAccumulator, HOLD_MARKERS


TRAILER = "[SUMMARY: the summary][TITLE: The Title]"


def test_2207_trailer_split_keeps_reply():
    """Reply and trailer stream as separate blocks; result is EMPTY.
    The old last-block-wins drain delivered only the trailer."""
    acc = TurnAccumulator()
    acc.add_text("Yes — the wiki has your guide under Documents.")
    acc.add_text(TRAILER)
    out = acc.finalize("")
    assert "the wiki has your guide" in out
    assert "[SUMMARY:" in out  # trailer intact for downstream meta extraction


def test_2219_trailer_only_result_keeps_reply():
    """Result echoes the LAST message — the bare trailer. Preferring
    it served the one-line summary as Neo's whole answer."""
    acc = TurnAccumulator()
    acc.add_text("Welcome aboard! I'm Neo — here's what I can do.")
    acc.add_text(TRAILER)
    out = acc.finalize(TRAILER)  # result = trailer only
    assert "Welcome aboard" in out


def test_2139_short_closer_keeps_cheat_sheet():
    """A long answer, then tools, then a short real closer.
    result = the closer; preferring it discarded the cheat sheet mid-call."""
    sheet = "Here's your cheat sheet — " + "talking point. " * 200
    closer = "Links are above — I'm standing by."
    acc = TurnAccumulator()
    acc.add_text(sheet)
    acc.add_text(closer)
    out = acc.finalize(closer)
    assert "cheat sheet" in out and "standing by" in out


def test_multi_message_turn_streams_and_never_double_delivers():
    """Plain blocks stream out as beats; card/meta blocks are
    held; finalize returns ONLY the held remainder."""
    partials: list[str] = []
    acc = TurnAccumulator(on_partial=partials.append)
    acc.add_text("Got it — pulling context.")
    acc.add_text('[DRAFT_CARD: {"type":"email","draft_id":"d1"}] review this')
    acc.add_text("Found it. Here's the answer.")
    acc.add_text(TRAILER)
    out = acc.finalize(TRAILER)
    assert partials == ["Got it — pulling context.", "Found it. Here's the answer."]
    assert acc.partials_posted == 2
    assert "DRAFT_CARD" in out and "[SUMMARY:" in out
    assert "pulling context" not in out  # nothing delivered twice


def test_interrupted_turn_stops_streaming_but_holds_blocks():
    flag = {"stop": False}
    partials: list[str] = []
    acc = TurnAccumulator(on_partial=partials.append,
                          is_interrupted=lambda: flag["stop"])
    acc.add_text("beat one")
    flag["stop"] = True
    acc.add_text("beat two after interrupt")
    assert partials == ["beat one"]
    assert "beat two after interrupt" in acc.finalize("")


def test_failing_partial_callback_loses_nothing():
    def boom(_text: str) -> None:
        raise RuntimeError("renderer down")
    acc = TurnAccumulator(on_partial=boom)
    acc.add_text("important content")
    assert acc.partials_posted == 0
    assert "important content" in acc.finalize("")


def test_no_text_blocks_falls_back_to_result():
    acc = TurnAccumulator()
    assert acc.finalize("only the result field") == "only the result field"


def test_hold_markers_cover_all_card_kinds():
    for marker in HOLD_MARKERS:
        partials: list[str] = []
        acc = TurnAccumulator(on_partial=partials.append)
        acc.add_text(f"prose with {marker} inside")
        assert partials == [], marker


def test_retain_streamed_tee_keeps_full_final():
    """Voice tee mode: beats stream out AND stay in the final delivery —
    callback parking / completion posts need the whole answer."""
    partials: list[str] = []
    acc = TurnAccumulator(on_partial=partials.append, retain_streamed=True)
    acc.add_text("beat one")
    acc.add_text("the full answer")
    out = acc.finalize("")
    assert partials == ["beat one", "the full answer"]
    assert "beat one" in out and "the full answer" in out
