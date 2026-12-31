"""StreamingContextScrubber — the egress gate for token-delta previews (F1).

Today nothing in Neo sees a partial message: every gate on the chat path
(``HOLD_MARKERS`` substring check, the head-anchored ``is_internal_beat``,
``turn_meta.extract``, render-time ``_redact_args``) assumes a COMPLETE
text block. Token deltas split anywhere — mid-word, mid-marker, mid-secret
— so none of those gates can run on a raw delta:

  * ``[DRAFT_CARD`` can arrive as ``[DRA`` + ``FT_CARD:…``; a per-chunk
    substring check misses it.
  * ``is_internal_beat`` is head-anchored and undecidable until the block
    head exists.
  * a secret (``xoxb-…``, ``sk-ant-…``, a PEM key) can straddle any delta
    boundary.

This module is the stateful holdback layer that makes a live preview safe.
One ``StreamScrubber`` instance per text BLOCK (reset per block, like
``TurnAccumulator.add_text`` is called per block). Contract:

  * ``feed(delta) -> str``  — returns the text now SAFE to append to the
    preview (possibly ``""``). Safe means: the block head passed the
    internal-monologue gate, no hold marker has appeared, and every
    released character sits before a whitespace boundary so no partial
    word — and therefore no partial token-shaped secret — ever escapes.
    Released text has ``SECRET_PATTERNS`` applied.
  * ``flush() -> str``      — end of block: releases the scrubbed
    remainder (the final text needs no straddle holdback).
  * ``suppressed``          — head gate fired (internal monologue /
    compaction preamble): this block previews NOTHING. The end-of-turn
    pipeline still owns the full block; preview is strictly a preview.
  * ``held``                — a ``HOLD_MARKERS`` marker appeared: preview
    is FROZEN from that point (prose already released stays — it was
    scrubbed and marker-free; the authoritative delivery replaces the
    whole preview bubble anyway). Cards and trailers always go through
    the full delivery pipeline, never the preview.

Design consequence this enforces: streamed text is PROVISIONAL. The
whole-message pipeline (``stream_drain.TurnAccumulator`` → delivery)
remains the source of truth; a preview is replaced by it, never trusted
over it.

Honest residual risk, stated in the plan the super admin approved: a secret matching
no known pattern still streams — strictly MORE scanning than today, where
message bodies get none.

Known cosmetic limits (documented, deliberate):
  * a block whose head is the SDK compaction preamble is not previewed at
    all (rare; final delivery strips it properly);
  * compaction text appearing MID-block is not stripped from the preview
    (final delivery strips it).
"""
from __future__ import annotations

import re

from .stream_drain import HOLD_MARKERS, is_internal_beat, _COMPACTION_RE

REDACTED = "[REDACTED]"

# Value-shaped secrets that must never reach a preview. Mirrors the proven
# SECRET_PATTERNS list from the legacy email runner's outbound-email
# gate (module deleted — it auto-sent on a [+send] marker);
# this is now the canonical copy.
# Conservative — false positives are fine; missed leaks are not.
SECRET_PATTERNS = [
    re.compile(r"xox[baeprs]-[A-Za-z0-9-]{10,}"),                     # Slack tokens
    re.compile(r"sk-ant-[A-Za-z0-9_-]{20,}"),                          # Anthropic
    re.compile(r"sk-[A-Za-z0-9]{20,}"),                                # OpenAI / generic
    re.compile(r"ghp_[A-Za-z0-9]{30,}"),                               # GitHub PAT
    re.compile(r"gho_[A-Za-z0-9]{30,}"),                               # GitHub OAuth
    re.compile(r"github_pat_[A-Za-z0-9_]{50,}"),                       # GitHub fine-grained
    re.compile(r"AKIA[0-9A-Z]{16}"),                                   # AWS access key
    re.compile(r"-----BEGIN[^-]+PRIVATE KEY-----[\s\S]*?-----END[^-]+PRIVATE KEY-----"),
    re.compile(r"AIza[0-9A-Za-z_-]{35}"),                              # Google API key
    re.compile(r"ya29\.[0-9A-Za-z_-]{20,}"),                           # Google OAuth access token
    re.compile(r"1//[0-9A-Za-z_-]{40,}"),                              # Google refresh token
    re.compile(r"eyJ[A-Za-z0-9_-]{10,}\.eyJ[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}"),  # JWT
]

# Why a plain whitespace boundary is marker-safe: no HOLD_MARKERS marker
# contains whitespace, so a partial marker prefix (``[DRA``) can never sit
# before the last whitespace — it stays in the unreleased tail until the
# full marker lands (→ held) or proves to be ordinary text. The ONE
# multi-word secret shape is a PEM block ("-----BEGIN RSA PRIVATE KEY----"
# has spaces), so an in-progress PEM gets its own explicit holdback below.
_PEM_BEGIN = "-----BEGIN"
_PEM_COMPLETE = re.compile(r"-----BEGIN[^-]+PRIVATE KEY-----[\s\S]*?-----END[^-]+PRIVATE KEY-----")

# The SDK continuation preamble, matched INCREMENTALLY: while the head of
# the block is still a prefix of this literal, the verdict is "wait".
_COMPACTION_HEAD = "This session is being continued"

# The monologue regexes conclude within the first few words; once this much
# non-preamble head text exists with no match, the head is judged genuine.
_HEAD_DECIDE_CHARS = 64

_LAST_WS = re.compile(r"\s(?=\S*$)")


def scrub_secrets(text: str) -> str:
    """Apply every SECRET_PATTERNS redaction to a COMPLETE piece of text."""
    out = text
    for pat in SECRET_PATTERNS:
        out = pat.sub(REDACTED, out)
    return out


class StreamScrubber:
    """Stateful per-block holdback scrubber. See module docstring."""

    def __init__(self) -> None:
        self._buf = ""              # accumulated, not-yet-released text
        self._head_decided = False
        self.suppressed = False     # head gate: internal beat → preview nothing
        self.held = False           # hold marker: preview frozen, pipeline owns block
        self.released = ""          # everything handed to the preview so far

    # -- public API ---------------------------------------------------------

    def feed(self, delta: str) -> str:
        """Accumulate one delta; return text now safe to preview ("" if none)."""
        if not isinstance(delta, str) or not delta:
            return ""
        self._buf += delta
        return self._drain(final=False)

    def flush(self) -> str:
        """End of block: release the scrubbed remainder."""
        return self._drain(final=True)

    # -- internals ----------------------------------------------------------

    def _drain(self, *, final: bool) -> str:
        if self.held or self.suppressed:
            return ""
        buf = self._buf

        # 1. HEAD GATE — withhold everything until the block head is judged.
        if not self._head_decided:
            # Strip a completed compaction preamble so the judgment (and the
            # eventual release) run on the real head, not SDK plumbing.
            # Mid-stream the regex's \Z alternative would eat REAL text that
            # merely hasn't finished arriving — only strip once the "\n\n"
            # terminator is actually in the buffer (or at flush, when the
            # block truly ends where the match ends).
            m = _COMPACTION_RE.search(buf)
            if m is not None and (final or buf[m.start():m.end()].endswith("\n\n")):
                buf = self._buf = (buf[:m.start()] + buf[m.end():]).lstrip()
            probe = buf.strip()
            if not final:
                if not probe:
                    return ""                       # whitespace so far — wait
                if probe.startswith(_COMPACTION_HEAD) or _COMPACTION_HEAD.startswith(probe):
                    return ""                       # mid-preamble — wait
                if "\n" not in probe and len(probe) < _HEAD_DECIDE_CHARS:
                    return ""                       # head too short to judge
            if is_internal_beat(buf):
                self.suppressed = True
                return ""
            self._head_decided = True

        # 2. HOLD MARKERS — a card/meta block belongs to the full pipeline.
        if any(m in buf for m in HOLD_MARKERS):
            self.held = True
            return ""

        # 3. BOUNDARY — release only up to the last whitespace, so no
        #    partial word (= no partial token) ever escapes.
        if final:
            candidate, rest = buf, ""
        else:
            m = _LAST_WS.search(buf)
            if m is None:
                return ""                           # one unfinished word — wait
            cut = m.end()
            candidate, rest = buf[:cut], buf[cut:]

        # 4. IN-PROGRESS PEM — hold from a dangling BEGIN until its END
        #    arrives (the complete pattern then redacts it), or redact the
        #    dangling tail outright at flush.
        idx = candidate.find(_PEM_BEGIN)
        while idx != -1:
            m2 = _PEM_COMPLETE.search(candidate, idx)
            if m2 is not None and m2.start() == idx:
                idx = candidate.find(_PEM_BEGIN, m2.end())
                continue
            if final:
                candidate = candidate[:idx] + REDACTED
                rest = ""
            else:
                rest = candidate[idx:] + rest
                candidate = candidate[:idx]
            break

        if not candidate:
            return ""

        out = scrub_secrets(candidate)
        self._buf = rest
        self.released += out
        return out
