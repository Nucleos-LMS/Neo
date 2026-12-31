"""Editing a past message in a task thread.

A person can fix a typo, or change their mind, in a message they already
sent, anywhere in the thread. The thread shows the new text (with an
"edited" marker and the prior versions one tap away). Neo hears about it IN
THE BACKGROUND, not as a new message:

1. NOTE ON THE NEXT TURN. Every edit records a pending note on the task
   (``message_edits.note_consumed_at IS NULL``). The next turn's dispatched
   prompt is prefixed with a clearly labelled block built by
   :func:`notes_block`, and the notes are consumed so they are seen once:

       [Message edited] Your message from Fri Dec 4 2:56 PM PST was changed:
       "…send teh plan to…" -> "…send the plan to…"

   A warm session's history still holds the OLD words, which is why the
   note exists at all; a cold session rebuilds the thread from the stored
   rows, which already carry the new text.

2. A WAKE ONLY WHEN IT MATTERS. A pure typo fix never starts a turn. An
   edit that :func:`is_material` flags (numbers, names, dates, negation, a
   real wording change, or more than ~15% of the text) AND that came after
   Neo already answered goes to a one-shot fast-model gate
   (:func:`edit_changes_reply`) that reads the edit next to Neo's replies.
   Only a "yes, this changes what Neo said or did" wakes a turn, and that
   turn is told to answer with just what changes. A turn that is already
   running is never woken; the note waits for the next one.

Everything here is pure (no store, no web) except :func:`edit_changes_reply`,
which takes an injectable ``complete_json`` so tests never hit a model.
"""

from __future__ import annotations

import difflib
import logging
import re
import unicodedata
from datetime import datetime
from typing import Callable, Iterable, Optional

log = logging.getLogger(__name__)

# The body a WAKE turn's stored row carries. It renders as a Neo chip (author
# 'reminder' — see MessageList) and the SPA strips this prefix for the label.
WAKE_PREFIX = "✏️ **Message edited:**"

# ---------------------------------------------------------------------------
# Materiality
# ---------------------------------------------------------------------------

# Words whose addition or removal does not change what was asked. A missing
# "the" or a doubled "to" is a typo, not a new instruction.
_FILLER = frozenset("""
a an the to of and or is it i so just um uh like that this be am are was in
on at for with as my me you we our your its oh ok okay pls please hey hi
""".split())

# Flipping one of these flips the meaning ("do send it" / "don't send it"),
# however small the edit looks. Compared on the normalized form, where the
# apostrophe is gone ("don't" -> "dont").
_NEGATION = frozenset("""
not no never dont cant cannot wont isnt arent wasnt werent doesnt didnt
shouldnt wouldnt couldnt hasnt havent hadnt mustnt neither nor none nobody
nothing without stop cancel
""".split())

_DATE_WORDS = frozenset("""
mon monday tue tues tuesday wed wednesday thu thur thurs thursday fri friday
sat saturday sun sunday today tomorrow yesterday tonight morning afternoon
evening noon midnight jan january feb february mar march apr april may june
jul july aug august sep sept september oct october nov november dec december
am pm week month year
""".split())

# Share of the (normalized) text that may change before an edit is material
# on size alone, whatever the words were.
MATERIAL_RATIO = 0.15
SIZE_RULE_MIN_CHARS = 60

_WORD_RE = re.compile(r"\w+(?:['’]\w+)*", re.UNICODE)


def _norm_word(w: str) -> str:
    return re.sub(r"['’]", "", w).lower()


def _words(text: str) -> list[str]:
    return [_norm_word(w) for w in _WORD_RE.findall(text or "")]


def _similar(a: str, b: str) -> bool:
    """A spelling fix of the same word: "teh"/"the", "recieve"/"receive",
    "Jonh"/"John". Numbers are never "similar" (3 -> 4 is not a typo fix)."""
    if any(ch.isdigit() for ch in a + b):
        return False
    if a == b:
        return True
    shorter = min(len(a), len(b))
    if shorter <= 2:
        return False
    # Same letters, swapped (a transposition) — the most common typo.
    if sorted(a) == sorted(b) and len(a) == len(b):
        return True
    return difflib.SequenceMatcher(None, a, b).ratio() >= 0.75


def is_material(old: str, new: str) -> bool:
    """True when an edit plausibly changes what was MEANT, not just how it
    was spelled. Deliberately conservative toward "material": a false
    positive costs one cheap gate call, a false negative means Neo carries
    on with a superseded number.

    Not material: whitespace, punctuation, case, apostrophes, a misspelled
    word corrected, filler words added/removed.
    Material: any change to digits, a negation word added/removed, a
    weekday/month/time word changed, a substantive word added, removed or
    replaced by a different word, or more than MATERIAL_RATIO of the text.
    """
    a, b = _words(old), _words(new)
    if a == b:
        return False  # whitespace / punctuation / case only
    joined_a, joined_b = " ".join(a), " ".join(b)
    # The size rule needs a message long enough for a percentage to mean
    # anything: in "teh" -> "the" one swapped letter is a third of the text.
    if max(len(joined_a), len(joined_b)) >= SIZE_RULE_MIN_CHARS:
        ratio = difflib.SequenceMatcher(None, joined_a, joined_b,
                                        autojunk=False).ratio()
        if 1.0 - ratio > MATERIAL_RATIO:
            return True
    sm = difflib.SequenceMatcher(None, a, b, autojunk=False)
    for op, i1, i2, j1, j2 in sm.get_opcodes():
        if op == "equal":
            continue
        removed, added = a[i1:i2], b[j1:j2]
        touched = removed + added
        if any(any(ch.isdigit() for ch in w) for w in touched):
            return True
        if any(w in _NEGATION for w in touched):
            return True
        if op == "replace" and len(removed) == len(added):
            for x, y in zip(removed, added):
                if x == y:
                    continue
                if (x in _DATE_WORDS or y in _DATE_WORDS):
                    return True
                if not _similar(x, y):
                    return True
            continue
        # Unpaired words (an insert, a delete, or an uneven replace): a typo
        # that split/merged a word ("alot" -> "a lot") compares as one string.
        if op == "replace" and _similar("".join(removed), "".join(added)):
            continue
        if any(w not in _FILLER for w in touched):
            return True
    return False


# ---------------------------------------------------------------------------
# Compact diff for the note
# ---------------------------------------------------------------------------

_TOKEN_RE = re.compile(r"\s+|[^\s]+")

# Tokens (words + the whitespace between them) of context either side of a
# change, the longest a single quoted side may run, and how many separate
# hunks are quoted before the rest is summarised.
CONTEXT_TOKENS = 8
MAX_SIDE_CHARS = 220
MAX_HUNKS = 4
# A full unified diff is appended only when the whole message is this small.
FULL_DIFF_MAX_CHARS = 1200
FULL_DIFF_MAX_LINES = 12


def _clip(s: str, limit: int = MAX_SIDE_CHARS) -> str:
    s = " ".join(s.split())
    if len(s) <= limit:
        return s
    keep = (limit - 3) // 2
    return s[:keep].rstrip() + " … " + s[-keep:].lstrip()


def diff_hunks(old: str, new: str, *, context: int = CONTEXT_TOKENS,
               max_hunks: int = MAX_HUNKS) -> tuple[list[tuple[str, str]], int]:
    """(hunks, omitted): each hunk is a (before, after) pair of snippets —
    the changed words with a little surrounding context, "…" marking where
    the snippet was cut out of the larger message. Changes closer together
    than the context window merge into one hunk. ``omitted`` counts hunks
    past ``max_hunks``."""
    ta, tb = _TOKEN_RE.findall(old or ""), _TOKEN_RE.findall(new or "")
    sm = difflib.SequenceMatcher(None, ta, tb, autojunk=False)
    changes = [op for op in sm.get_opcodes() if op[0] != "equal"]
    if not changes:
        return [], 0
    # Merge changes whose gap is within two context windows.
    groups: list[list[int]] = []  # [i1, i2, j1, j2]
    for _, i1, i2, j1, j2 in changes:
        if groups and i1 - groups[-1][1] <= 2 * context:
            g = groups[-1]
            g[1], g[3] = i2, j2
        else:
            groups.append([i1, i2, j1, j2])
    hunks = []
    for i1, i2, j1, j2 in groups[:max_hunks]:
        lo = max(0, i1 - context)
        hi_a = min(len(ta), i2 + context)
        # Context after the change is the same tokens on both sides.
        hi_b = j2 + (hi_a - i2)
        lo_b = j1 - (i1 - lo)
        pre = "…" if lo > 0 else ""
        post_a = "…" if hi_a < len(ta) else ""
        post_b = "…" if hi_b < len(tb) else ""
        before = pre + _clip("".join(ta[lo:hi_a])) + post_a
        after = pre + _clip("".join(tb[lo_b:hi_b])) + post_b
        hunks.append((before, after))
    return hunks, max(0, len(groups) - max_hunks)


def full_diff(old: str, new: str) -> str:
    """A unified line diff, ONLY for a small multi-line message (it says
    more than the snippets there); "" otherwise."""
    if len(old or "") > FULL_DIFF_MAX_CHARS or len(new or "") > FULL_DIFF_MAX_CHARS:
        return ""
    a, b = (old or "").splitlines(), (new or "").splitlines()
    if max(len(a), len(b)) < 2:
        return ""  # one-liners: the snippet already IS the whole diff
    lines = list(difflib.unified_diff(a, b, "before", "after", lineterm="", n=1))
    if not lines or len(lines) > FULL_DIFF_MAX_LINES + 3:
        return ""
    return "\n".join(lines)


def _when(ts: int, tz: str) -> str:
    try:
        from zoneinfo import ZoneInfo
        dt = datetime.fromtimestamp(int(ts), ZoneInfo(tz))
    except Exception:  # noqa: BLE001 — an unloadable zone is not worth a crash
        dt = datetime.utcfromtimestamp(int(ts))
        return dt.strftime("%a %b %-d %-I:%M %p UTC")
    return dt.strftime("%a %b %-d %-I:%M %p %Z")


def describe_edit(old: str, new: str, *, created_at: int, edited_at: int,
                  tz: str = "America/Los_Angeles",
                  whose: str = "Your message") -> str:
    """One note line (plus an optional small diff) for one edit. ``whose``
    reads from Neo's point of view: "Avery's message", "A message"."""
    hunks, omitted = diff_hunks(old, new)
    when = _when(created_at, tz)
    head = f"{whose} from {when} was changed"
    if not hunks:
        return f"{head} (whitespace only)."
    parts = [f'"{b}" -> "{a}"' for b, a in hunks]
    text = f"{head}: " + "; ".join(parts)
    if omitted:
        text += f" (+{omitted} more change{'s' if omitted != 1 else ''})"
    text += "."
    fd = full_diff(old, new)
    if fd:
        text += "\n  Full diff:\n" + "\n".join("    " + ln for ln in fd.splitlines())
    return text


def notes_block(lines: Iterable[str]) -> str:
    """The labelled block prefixed onto the next turn's prompt."""
    lines = [ln for ln in lines if ln]
    if not lines:
        return ""
    return ("[Message edited — background note, nobody typed this. Earlier "
            "messages in this thread were edited after they were sent; the "
            "thread now shows the new text. The CURRENT wording wins. Fold it "
            "in silently when it changes nothing you said or did (a typo fix). "
            "When it does (a number, name, date, recipient or reversed "
            "instruction you already acted on), say in a sentence what changes "
            "and correct or re-do that part; never re-send anything "
            "outward-facing without the usual card:\n"
            + "\n".join(f"- {ln}" for ln in lines) + "]")


# ---------------------------------------------------------------------------
# Does this edit change what Neo said? (the wake gate)
# ---------------------------------------------------------------------------

_GATE_SYSTEM = (
    "A person edited a message they had already sent in a chat with an AI "
    "assistant, after the assistant replied. Decide whether the edit changes "
    "anything the assistant said or did, so that the assistant should send a "
    "short follow-up. Answer matters=false for a cosmetic or clarifying edit "
    "that the replies already handle correctly; matters=true when a reply is "
    "now wrong, stale, or acted on the old wording (a different number, "
    "name, date, recipient, or a reversed instruction)."
)
_GATE_SCHEMA = {
    "type": "object",
    "properties": {"matters": {"type": "boolean"}},
    "required": ["matters"],
    "additionalProperties": False,
}


def _default_json(prompt: str, *, system: str, schema: dict, purpose: str,
                  timeout: float, requester: str | None, store=None):
    try:
        from neo.core import intelligence
    except Exception:  # noqa: BLE001
        return None
    return intelligence.complete_json(
        prompt, purpose=purpose, max_tokens=30, schema=schema,
        system=system, timeout=timeout, requester=requester, store=store,
    )


def edit_changes_reply(old: str, new: str, replies_after: list[str], *,
                       complete_json: Optional[Callable] = None,
                       timeout: float = 8.0,
                       requester: Optional[str] = None,
                       store=None) -> Optional[bool]:
    """True/False from the fast model; None when the call failed (the caller
    decides the fallback). No replies after the message = nothing to change."""
    if not replies_after:
        return False
    hunks, _ = diff_hunks(old, new)
    change = "; ".join(f'"{b}" -> "{a}"' for b, a in hunks) or "(none)"
    replies = "\n---\n".join(r[:1500] for r in replies_after[-3:])
    prompt = (f"Original message:\n{(old or '')[:2000]}\n\n"
              f"Edited message:\n{(new or '')[:2000]}\n\n"
              f"Change: {change}\n\n"
              f"Assistant replies sent after the original:\n{replies}\n\nJSON:")
    # The call is FOR the person who edited the message (their seat first).
    call = complete_json or (lambda p, **kw: _default_json(
        p, requester=requester, store=store, **kw))
    try:
        raw = call(prompt, system=_GATE_SYSTEM, schema=_GATE_SCHEMA,
                   purpose="message_edit", timeout=timeout)
    except Exception:  # noqa: BLE001
        log.info("message_edits gate failed", exc_info=True)
        return None
    if isinstance(raw, dict) and isinstance(raw.get("matters"), bool):
        return raw["matters"]
    return None


def wake_body(who: str, when: str) -> str:
    """The stored row of a wake turn (rendered as Neo's "edit noticed" chip).
    The diff itself rides the background note prefixed to the prompt."""
    # Human-readable only: this row is shown in the thread (the chip) and
    # mirrored to other surfaces. The reply-only-what-changes instruction is
    # added at turn time by tasks._with_edit_notes and never stored.
    return (f"{WAKE_PREFIX} {who} edited their message from {when}, "
            "after it had been answered.")


def normalize_text(s: str) -> str:
    """NFC + strip trailing whitespace: a re-save of identical text is not an edit."""
    return unicodedata.normalize("NFC", (s or "")).rstrip()
