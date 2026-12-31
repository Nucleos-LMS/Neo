"""Table tests for the F1 StreamingContextScrubber (neo/core/stream_scrubber.py).

Every row here is a straddle shape the whole-block gates cannot see: a hold
marker split across deltas, a secret split across deltas, a monologue head
split across deltas, an in-progress PEM block. The invariant under test is
single-sided: text the scrubber RELEASES is safe. Text it withholds is never
a bug — the end-of-turn pipeline still delivers the authoritative block.

These run in the neo suite so the promotion gate (G2.1) measures them.
Paths are relative to __file__ — never a hardcoded tree (the gate runs
suites in a detached worktree).
"""
import sys
from pathlib import Path


from neo.core.stream_scrubber import (  # noqa: E402
    REDACTED,
    SECRET_PATTERNS,
    StreamScrubber,
    scrub_secrets,
)
from neo.core.stream_drain import HOLD_MARKERS  # noqa: E402


def drive(chunks, flush=True):
    """Feed chunks through one scrubber; return (scrubber, preview_text)."""
    s = StreamScrubber()
    out = []
    for c in chunks:
        out.append(s.feed(c))
    if flush:
        out.append(s.flush())
    return s, "".join(out)


def char_chunks(text):
    """Worst-case delta split: one character at a time."""
    return list(text)


# ---------------------------------------------------------------------------
# Hold markers — split anywhere, never previewed
# ---------------------------------------------------------------------------

def test_marker_straddling_deltas_is_never_released():
    """[DRAFT_CARD arriving as [DRA + FT_CARD:… must hold, not leak."""
    s, out = drive(["[DRA", 'FT_CARD: {"type":"email","to":"x@y.com"}]'])
    assert out == ""
    assert s.held
    assert "DRAFT_CARD" not in s.released


def test_every_hold_marker_freezes_even_char_by_char():
    for marker in HOLD_MARKERS:
        block = f"{marker}: something that must not stream]"
        s, out = drive(char_chunks(block))
        assert out == "", f"{marker} leaked: {out!r}"
        assert s.held, f"{marker} did not hold"


def test_marker_after_prose_freezes_but_keeps_scrubbed_prose():
    """Prose released before a marker is fine (it was scrubbed and
    marker-free); from the marker on, the preview is frozen and the full
    pipeline owns the block."""
    s = StreamScrubber()
    head = s.feed("Here is the summary of the plan we agreed on today.\n\nNext: ")
    assert "summary of the plan" in head
    tail = s.feed('[DRAFT_CARD: {"type":"email"}]')
    assert tail == ""
    assert s.held
    assert s.flush() == ""
    assert "[DRAFT_CARD" not in s.released


def test_trailer_metadata_never_previews():
    s, out = drive(["Answer done.\n\n[TOOLS: gm", "ail]\n[SUMMARY: a line]"])
    assert "[TOOLS" not in out and "[SUMMARY" not in out
    assert s.held


# ---------------------------------------------------------------------------
# Secrets — split anywhere, redacted or withheld, never partially released
# ---------------------------------------------------------------------------

def test_secret_straddling_deltas_is_redacted():
    s, out = drive(["the token is xoxb-12345", "67890abcdefghij and that's bad\n"])
    assert "xoxb" not in out
    assert REDACTED in out
    assert "that's bad" in out


def test_partial_token_is_never_released_before_it_completes():
    """A token is one word; nothing after the last whitespace releases, so a
    prefix of a secret can never escape mid-stream."""
    s = StreamScrubber()
    first = s.feed(
        "Here is the deploy credential you asked about for the staging "
        "environment earlier: sk-ant-api03-abcdefghijklmnopq"
    )
    assert first.endswith("earlier: ")
    assert "sk-ant" not in first
    rest = s.feed("rstuvwxyz done\n") + s.flush()
    assert "sk-ant" not in rest
    assert REDACTED in rest


def test_known_secret_shapes_all_redact_through_the_stream():
    shapes = [
        "xoxb-0123456789-abcdefghij",
        "sk-ant-api03-" + "a" * 24,
        "sk-" + "b" * 24,
        "ghp_" + "c" * 36,
        "github_pat_" + "d" * 60,
        "AKIA" + "E" * 16,
        "AIza" + "f" * 35,
        "ya29." + "g" * 24,
        "1//" + "h" * 44,
        "eyJ" + "i" * 12 + ".eyJ" + "j" * 12 + "." + "k" * 12,
    ]
    for secret in shapes:
        block = f"the credential value is {secret} so redact it\n"
        _, out = drive(char_chunks(block))
        assert secret not in out, f"leaked: {secret[:12]}…"
        assert REDACTED in out


def test_pem_block_held_midstream_and_redacted_when_complete():
    pem = (
        "-----BEGIN RSA " "PRIVATE KEY-----\n"  # split: a whole PEM head trips the release gate
        "MIIEowIBAAKCAQEA7 base64 base64\n"
        "-----END RSA PRIVATE KEY-----"
    )
    s = StreamScrubber()
    a = s.feed("the key file reads as follows today:\n-----BEGIN RSA ")
    assert "BEGIN" not in a  # dangling PEM head is withheld, not released
    b = s.feed("PRIVATE KEY-----\nMIIEowIBAAKCAQEA7 base64 base64\n")
    assert "MIIE" not in (a + b)
    c = s.feed("-----END RSA PRIVATE KEY----- done\n") + s.flush()
    whole = a + b + c
    assert "PRIVATE KEY" not in whole
    assert REDACTED in whole
    assert "done" in whole
    assert pem not in whole


def test_dangling_pem_at_flush_is_redacted_outright():
    s, out = drive(["dumping: -----BEGIN RSA " "PRIVATE KEY-----\nMIIEow partial"])
    assert "MIIEow" not in out
    assert out.endswith(REDACTED)


# ---------------------------------------------------------------------------
# Head gate — monologue / compaction heads preview nothing
# ---------------------------------------------------------------------------

def test_monologue_head_suppresses_block_even_straddled():
    s, out = drive(["The us", "er is asking me to delete the series. I'll start now."])
    assert out == ""
    assert s.suppressed


def test_updating_notes_head_suppresses():
    s, out = drive(char_chunks("Updating NOTES.md with the new state before finishing."))
    assert out == ""
    assert s.suppressed


def test_compaction_preamble_block_previews_nothing():
    s, out = drive([
        "This session is being continued from a previous conversation that "
        "ran out of context. The conversation is summarized below."
    ])
    assert out == ""
    assert s.suppressed


def test_text_after_terminated_compaction_preamble_streams():
    s, out = drive([
        "This session is being continued from a previous conversation that "
        "ran out of context.\n\n",
        "Picking the work back up: the branch is green and pushed.\n",
    ])
    assert "branch is green" in out
    assert "session is being continued" not in out
    assert not s.suppressed


def test_compaction_zz_alternative_does_not_eat_pending_real_text():
    """The preamble regex's \\Z alternative matches to end-of-buffer. Mid-
    stream, an UNTERMINATED preamble must release nothing AND must not be
    stripped prematurely — stripping at that moment would delete the real
    text still arriving behind it. Once the \\n\\n terminator lands, the
    preamble paragraph goes (prod strip_compaction semantics) and the real
    text streams."""
    s = StreamScrubber()
    early = s.feed(
        "This session is being continued from a previous conversation that "
        "ran out of context. Resuming: the gate "
    )
    assert early == ""  # unterminated preamble: wait, don't strip, don't leak
    out = s.feed("passed.\n\nThe branch shipped and the deploy is healthy.\n")
    out += s.flush()
    assert "branch shipped" in out
    assert "session is being continued" not in out


# ---------------------------------------------------------------------------
# Benign prose — streams, and nothing is lost or duplicated
# ---------------------------------------------------------------------------

def test_plain_prose_streams_and_reassembles_exactly():
    text = (
        "Here's what I found: the cache hit rate is 94.3%, so the prefix is "
        "already stable.\n\nThe real gap is the 18 seconds of silence before "
        "the first token reaches the screen.\n"
    )
    s, out = drive(char_chunks(text))
    assert out == text
    assert s.released == text
    assert not s.held and not s.suppressed


def test_short_block_releases_on_flush():
    s, out = drive(["Done."])
    assert out == "Done."


def test_whitespace_only_block_previews_nothing():
    s, out = drive(["  \n  \n "])
    assert out == ""


def test_head_gate_withholds_until_judgeable_then_releases_everything():
    """Nothing releases before the head is judged; after judgment the
    withheld head comes out with the rest."""
    s = StreamScrubber()
    early = s.feed("Shipped. ")  # < 64 chars, no newline: unjudgeable yet
    assert early == ""
    rest = s.feed("The gate passed all three suites and the deploy is healthy.\n")
    assert rest.startswith("Shipped. ")
    assert "deploy is healthy" in rest + s.flush()


def test_scrub_secrets_is_idempotent_on_clean_text():
    clean = "Totals: $10.00, arriving Friday. Nothing sensitive here."
    assert scrub_secrets(clean) == clean


def test_secret_patterns_list_is_nonempty_and_compiled():
    assert SECRET_PATTERNS and all(hasattr(p, "sub") for p in SECRET_PATTERNS)
