"""F1 stage 2 — LivePreviewWriter: the scrub-then-write contract.

The invariant these rows pin: NO text reaches the store except what a
StreamScrubber instance RELEASED. Every write path goes released-text →
``_write`` → ``set_live_preview``; a raw delta has no route to the store.
The fake store records every body ever written, so the straddle tests can
assert over the full write history, not just the final state.

These run in the core suite so the promotion gate (G2.1) measures them.
Paths are relative to __file__ — never a hardcoded tree (the gate runs
suites in a detached worktree).
"""
import sys
from pathlib import Path


from neo.core import live_preview  # noqa: E402
from neo.core.live_preview import FLAG, LivePreviewWriter  # noqa: E402
from neo.core.stream_scrubber import REDACTED  # noqa: E402


class FakeStore:
    def __init__(self):
        self.rows: dict[int, str] = {}
        self.writes: list[str] = []   # EVERY body ever written, in order
        self.clears = 0

    def set_live_preview(self, task_number, body, *, started_at, now):
        self.rows[task_number] = body
        self.writes.append(body)

    def clear_live_preview(self, task_number):
        self.rows.pop(task_number, None)
        self.clears += 1


def start(block_type="text"):
    return {"type": "content_block_start", "index": 0,
            "content_block": {"type": block_type}}


def delta(text, kind="text_delta"):
    return {"type": "content_block_delta", "index": 0,
            "delta": {"type": kind, "text": text}}


def stop():
    return {"type": "content_block_stop", "index": 0}


def writer(min_interval=0.0):
    st = FakeStore()
    return st, LivePreviewWriter(st, 7, min_interval=min_interval)


# --------------------------------------------------------------------------- #
# The flag                                                                     #
# --------------------------------------------------------------------------- #

def test_flag_defaults_off(monkeypatch):
    monkeypatch.delenv(FLAG, raising=False)
    assert live_preview.enabled() is False


def test_flag_truthy_values(monkeypatch):
    for v in ("1", "true", "YES", " on "):
        monkeypatch.setenv(FLAG, v)
        assert live_preview.enabled() is True
    for v in ("0", "false", "", "off"):
        monkeypatch.setenv(FLAG, v)
        assert live_preview.enabled() is False


# --------------------------------------------------------------------------- #
# Scrub-before-write                                                           #
# --------------------------------------------------------------------------- #

def test_straddled_secret_never_reaches_a_store_write():
    st, w = writer()
    text = (
        "Here is a perfectly ordinary streamed answer that clears the head "
        "gate without any trouble. The token xoxb-123456789012-abcdefghij "
        "must never render in a preview bubble."
    )
    # Split mid-secret: "xox" ends one delta, the rest arrives later.
    cut = text.index("xoxb-") + 3
    w.on_event(start())
    w.on_event(delta(text[:cut]))
    w.on_event(delta(text[cut:]))
    w.on_event(stop())
    assert st.writes, "benign prose around the secret should have streamed"
    for body in st.writes:
        assert "xoxb-123456789012" not in body
    assert REDACTED in st.rows[7]


def test_hold_marker_block_is_never_written():
    st, w = writer()
    marker = '[DRAFT_CARD: {"type":"email","draft_id":"x"}]'
    w.on_event(start())
    for ch in marker:  # worst case: one delta per character
        w.on_event(delta(ch))
    w.on_event(stop())
    assert st.writes == []


def test_monologue_head_block_is_never_written():
    st, w = writer()
    w.on_event(start())
    w.on_event(delta("The us"))
    w.on_event(delta("er is asking me to update the tracker before replying."))
    w.on_event(stop())
    assert st.writes == []


def test_thinking_block_deltas_are_ignored():
    st, w = writer()
    w.on_event(start(block_type="thinking"))
    w.on_event(delta("secret internal reasoning the user must not see. " * 3,
                     kind="thinking_delta"))
    w.on_event(delta("secret internal reasoning the user must not see. " * 3))
    w.on_event(stop())
    assert st.writes == []


def test_tool_input_json_deltas_are_ignored():
    st, w = writer()
    w.on_event(start(block_type="tool_use"))
    w.on_event(delta('{"command": "cat ~/.env"}', kind="input_json_delta"))
    w.on_event(stop())
    assert st.writes == []


# --------------------------------------------------------------------------- #
# Write mechanics                                                              #
# --------------------------------------------------------------------------- #

LONG = ("A long ordinary sentence that sails straight through the head gate "
        "because it is clearly real prose for the requester. ")


def test_throttle_bounds_mid_block_writes():
    st, w = writer(min_interval=60.0)
    w.on_event(start())
    for _ in range(10):
        w.on_event(delta(LONG))
    # First release writes immediately; the other nine are throttled.
    assert len(st.writes) == 1
    w.on_event(stop())  # block end always flushes
    assert len(st.writes) == 2
    assert st.rows[7].count("head gate") == 10


def test_multi_block_preview_joins_with_blank_line():
    st, w = writer()
    w.on_event(start())
    w.on_event(delta("First block of the answer, long enough to be judged "
                     "real prose by the head gate.\n"))
    w.on_event(stop())
    w.on_event(start())
    w.on_event(delta("Second block, also comfortably past the sixty-four "
                     "character head threshold.\n"))
    w.on_event(stop())
    assert "\n\n" in st.rows[7]
    assert st.rows[7].index("First block") < st.rows[7].index("Second block")


def test_finish_clears_the_row_exactly_once():
    st, w = writer()
    w.on_event(start())
    w.on_event(delta(LONG + "\n"))
    w.on_event(stop())
    assert 7 in st.rows
    w.finish()
    assert 7 not in st.rows and st.clears == 1
    w.finish()  # idempotent: no second clear
    assert st.clears == 1


def test_finish_without_any_write_clears_nothing():
    st, w = writer()
    w.finish()
    assert st.clears == 0


def test_malformed_events_never_raise():
    st, w = writer()
    w.on_event(None)
    w.on_event("not a dict")
    w.on_event({})
    w.on_event({"type": "content_block_delta"})          # delta before start
    w.on_event({"type": "content_block_stop"})           # stop before start
    w.on_event({"type": "content_block_start"})          # no content_block
    w.on_event({"type": "content_block_start",
                "content_block": {"type": "text"}})
    w.on_event({"type": "content_block_delta", "delta": None})
    w.on_event({"type": "content_block_delta", "delta": {"type": "text_delta",
                                                         "text": None}})
    assert st.writes == []


def test_store_errors_degrade_the_preview_not_the_turn():
    class ExplodingStore:
        def set_live_preview(self, *a, **k):
            raise RuntimeError("sqlite is on fire")

        def clear_live_preview(self, *a, **k):
            raise RuntimeError("still on fire")

    w = LivePreviewWriter(ExplodingStore(), 7, min_interval=0.0)
    w.on_event(start())
    w.on_event(delta(LONG + "\n"))   # write raises inside — must be swallowed
    w.on_event(stop())
    w.finish()                        # clear raises inside — must be swallowed


# --------------------------------------------------------------------------- #
# Stage 3 — poll_payload: the additive poll field                              #
# --------------------------------------------------------------------------- #

import time as _time  # noqa: E402


class ReadStore:
    """A store exposing only the read side, as the poll routes use it."""

    def __init__(self, row):
        self.row = row

    def get_live_preview(self, task_number):
        return self.row


def fresh_row(body="A streamed preview body.", age_secs=0):
    now = int(_time.time())
    return {"task_number": 7, "body": body,
            "started_at": now - age_secs - 1, "updated_at": now - age_secs}


def test_poll_payload_none_when_flag_off(monkeypatch):
    monkeypatch.delenv(FLAG, raising=False)
    assert live_preview.poll_payload(ReadStore(fresh_row()), 7) is None


def test_poll_payload_surfaces_a_fresh_row(monkeypatch):
    monkeypatch.setenv(FLAG, "1")
    out = live_preview.poll_payload(ReadStore(fresh_row()), 7)
    assert out is not None
    assert out["body"] == "A streamed preview body."
    assert out["updated_at"] and out["started_at"]


def test_poll_payload_none_when_no_row_or_empty_body(monkeypatch):
    monkeypatch.setenv(FLAG, "1")
    assert live_preview.poll_payload(ReadStore(None), 7) is None
    assert live_preview.poll_payload(ReadStore(fresh_row(body="  \n")), 7) is None


def test_poll_payload_none_when_row_is_stale(monkeypatch):
    # A kill -9 can orphan a row past every finish() path; it must never be
    # surfaced as a live preview once it stops updating.
    monkeypatch.setenv(FLAG, "1")
    stale = fresh_row(age_secs=live_preview._STALE_SECS + 5)
    assert live_preview.poll_payload(ReadStore(stale), 7) is None


def test_poll_payload_never_raises(monkeypatch):
    monkeypatch.setenv(FLAG, "1")

    class ExplodingReadStore:
        def get_live_preview(self, task_number):
            raise RuntimeError("sqlite is on fire")

    assert live_preview.poll_payload(ExplodingReadStore(), 7) is None
