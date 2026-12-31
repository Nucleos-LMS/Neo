"""Route incoming DMs to an existing thread when the topic continues prior work.

Problem: Each new DM in the Neo DM channel starts a fresh
Slack thread, which means a fresh Claude session with zero prior context.
When the super admin follows up on a planning thread an hour later by sending a
short note like "any update on the launch though", that short note becomes its
own thread and the model has no idea what "the launch" refers to.

This router lets bot.py make a smarter choice: given the new DM text and a
small set of the super admin's recently active threads, ask Haiku to decide whether
the new message is a topic-continuation of one of them. If yes, bot.py
replies in the new thread with a "continuing in <link>" pointer and runs
the actual work in the existing thread (preserving context).

Decision policy (per ticket 10-thread-as-task.md):
  confidence > 0.75   → action="existing"   (route to that thread)
  0.5 <= conf <= 0.75 → action="ask"        (ambiguous; surface options
                                             so the super admin picks)
  confidence <  0.5   → action="new"        (start a fresh thread)

A null/unavailable Haiku response degrades to action="new" — we never
want a flaky router to silently fold a new topic into an unrelated
thread. New thread is the safe default.
"""
from __future__ import annotations

import json
import logging
import re
import os
from dataclasses import dataclass, field
from typing import Callable, Optional

from neo.core import intelligence

from neo.core import thread_context

log = logging.getLogger("topic_router")

# Don't ship a long-running router into a Slack reply path. Haiku is fast
# but a network hiccup shouldn't block the bot from acking — fall back to
# "new" if the call doesn't return in time.
ROUTER_TIMEOUT_SEC = float(os.environ.get("TOPIC_ROUTER_TIMEOUT_SEC", "6.0"))

# Decision thresholds. Kept here (not in bot.py) so the router is the
# single source of truth for the policy + tests can pin them.
THRESHOLD_EXISTING = 0.75
# Raised from 0.5 (owner decision): a sub-threshold match should just start a
# fresh thread, not interrupt with a "which thread?" prompt. With ASK==EXISTING
# the ambiguous band is effectively gone — confidence > 0.75 routes to the
# existing thread, anything lower starts new.
THRESHOLD_ASK = 0.75

# In shared rooms (mpim / private_channel with other humans), cross-thread
# context jumps confuse the other participants — they never see the
# original thread. Raise the bar for redirecting in those rooms so only
# a near-certain match wins; everything else starts fresh. The "ask" band
# is collapsed too because surfacing options in a shared room is also
# confusing for the non-the super admin members. See
# bugs/router-no-cross-channel-redirect-in-shared.md.
THRESHOLD_EXISTING_SHARED = 0.92
SHARED_CHANNEL_TYPES = frozenset({"mpim", "private_channel", "group"})

# Phrases that force action=new, regardless of any topical overlap with
# existing threads. Matched as case-insensitive substring (the leading
# "new thread:" prefix is the canonical form; the others catch
# voice-to-text and natural-language variants the super admin uses in practice).
# Tested against the failure thread <dm channel id>/p1700008000008100.
_EXPLICIT_NEW_THREAD_PATTERNS = (
    "new thread:",
    "new thread,",
    "new thread ",
    "start a new thread",
    "start new thread",
    "fresh thread",
    "different thread",
    "separate thread",
    "in a new thread",
    "as a new thread",
    "make this a new thread",
    "this should be a new thread",
)


def _explicit_new_thread_request(text: str) -> bool:
    """True if ``text`` opens with (or clearly contains) an explicit
    "start a new thread" instruction. Substring match against
    lowercased text; conservative — false negatives are fine (the LLM
    router still gets to make the call), false positives would break
    topic continuation, so the patterns are tight."""
    low = (text or "").lower()
    return any(p in low for p in _EXPLICIT_NEW_THREAD_PATTERNS)


ROUTER_SYSTEM = """You decide whether a NEW Slack DM is a follow-up to an EXISTING open Slack thread, or a brand-new topic that should start its own thread. The DM's sender is named in the prompt.

People use Neo for short, asynchronous follow-ups all day. Each Slack thread acts like a project — one thread = one ongoing task / topic. Continuing a topic in its existing thread preserves Claude's context (prior MCP results, prior drafts). Starting a new thread loses all of that.

You will receive:
  - The new DM text
  - A short list of candidate open threads, each with a one-line topic summary AND the last 5-10 messages

Pick the candidate that the new DM most likely continues, OR decide it's a new topic.

## Output format (STRICT JSON, no other text)

```json
{
  "matched_thread_ts": "<thread_ts of the candidate, or null if new topic>",
  "confidence": 0.0-1.0,
  "reason": "<one short sentence explaining the choice>"
}
```

## Confidence scoring rubric

- 0.85+ : The new DM names a topic / entity / question that is clearly the subject of the candidate thread. ("any update on the launch though" after a planning thread that listed the launch as an open item)
- 0.75-0.85 : Strong topical overlap but slightly underspecified (e.g. pronoun reference "what did he say" right after a thread about a specific person)
- 0.5-0.75 : Plausible match but you're guessing. Multiple candidates could fit, or the new DM is short enough that "new topic" is also defensible.
- < 0.5 : New topic. The DM either names something not in any candidate, OR is a fresh-looking request ("draft an email to X", "what's on my calendar tomorrow") that's better started fresh.

## Strong signals for "existing"
- Pronouns / determiners with no antecedent in the new DM ("them", "that", "the second one", "any of those")
- Topic-continuation cues ("but what about", "also", "and", "though")
- Named entities (person, deal, doc) that appear in exactly one candidate's history

## Strong signals for "new" (matched_thread_ts=null)
- Imperative starts that introduce a fresh subject ("draft an email to X", "schedule X")
- Greetings / openers ("hey", "good morning", "you there")
- Subjects with no overlap to any candidate

## Tie-breaking
If two candidates seem equally plausible, pick the freshest one (top of the list) but lower confidence to the 0.5-0.75 band so the caller can ask the user which.

NEVER return a thread_ts that isn't in the candidate list."""


@dataclass
class RouteDecision:
    """Outcome of routing a new DM against the user's open threads.

    `action` is the only field bot.py needs to branch on:
      "existing" → spawn Claude in `thread_ts` (the existing thread)
      "ask"      → reply listing `candidates` so the super admin picks
      "new"      → keep the current behaviour (new thread per DM)
    """

    action: str  # "existing" | "ask" | "new"
    thread_ts: Optional[str]
    confidence: float
    reason: str = ""
    candidates: list[dict] = field(default_factory=list)


def _classify(
    confidence: float,
    *,
    threshold_existing: float = THRESHOLD_EXISTING,
    threshold_ask: float = THRESHOLD_ASK,
) -> str:
    if confidence > threshold_existing:
        return "existing"
    if confidence >= threshold_ask:
        return "ask"
    return "new"


def _is_shared_multi_user_room(
    channel_type: Optional[str], num_members: Optional[int]
) -> bool:
    """True when the source channel has other humans in it besides the super admin
    and the bot. Routing into a different thread (even same-channel) in
    those rooms is extra confusing for the other participants, so the
    router applies a stricter threshold."""
    if not channel_type:
        return False
    if channel_type not in SHARED_CHANNEL_TYPES:
        return False
    if num_members is None:
        # Unknown membership — be conservative and treat as shared.
        return True
    return num_members > 2


def _build_user_prompt(
    new_text: str, candidates: list[dict], new_author: str = "the user",
) -> str:
    """Render the candidate list + new DM into a single user-turn prompt.

    Kept deterministic + concise so the Haiku call is cheap and tests can
    assert against the rendered shape.

    Every author here is the REAL person. Both the candidate messages and the
    "New DM from ..." header used to say "the super admin" no matter who wrote them, so
    in a shared channel the router compared one person's new DM against a
    history that also claimed to be the owner's — the match signal a
    multi-person room most needs. ``new_author`` defaults to "the super admin", so a
    caller that resolves no sender gets the byte-identical prompt it got
    before.
    """
    if not candidates:
        return (
            "There are no open candidate threads. Respond with "
            '{"matched_thread_ts": null, "confidence": 0.0, '
            '"reason": "no candidates"}.\n\nNew DM:\n' + new_text
        )
    lines: list[str] = ["Candidate open threads (freshest first):", ""]
    for i, c in enumerate(candidates, 1):
        ts = c.get("thread_ts", "")
        summary = (c.get("last_topic_summary") or "(no summary)").strip()
        recent_msgs = c.get("recent_messages") or []
        lines.append(f"--- Candidate {i} ---")
        lines.append(f"thread_ts: {ts}")
        lines.append(f"summary: {summary}")
        if recent_msgs:
            lines.append("recent messages (oldest first):")
            for m in recent_msgs[-10:]:
                author = thread_context.feed_author(
                    m.get("author"), bot=bool(m.get("bot")),
                )
                body = (m.get("text") or "").strip()
                if not body:
                    continue
                lines.append(f"  {author}: {body[:400]}")
        lines.append("")
    lines.append(
        f"--- New DM from {thread_context.marker_name(new_author)} ---"
    )
    lines.append(new_text.strip() or "(empty)")
    return "\n".join(lines)


def _default_haiku_call(prompt: str, *, timeout_sec: float,
                        requester: Optional[str], store=None) -> str | None:
    """Default fast-model invocation via the shared intelligence engine.

    Returns the raw assistant text or None if anything fails. Failures
    here are non-fatal: the caller treats None as "couldn't decide" and
    defaults to action="new".
    """
    out = intelligence.complete(
        prompt,
        purpose="topic_router",
        max_tokens=300,
        system=ROUTER_SYSTEM,
        timeout=timeout_sec,
        requester=requester,
        store=store,
    )
    if out is None:
        log.info("topic_router: no routing answer; defaulting to a new thread")
        return None
    return out.strip() or None


def _parse_haiku_response(raw: str) -> tuple[Optional[str], float, str]:
    """Extract (matched_thread_ts, confidence, reason) from the model's JSON.

    Tolerant to markdown fences and trailing prose around the JSON block.
    Returns (None, 0.0, "<error>") on parse failure so the caller can
    default to action="new".
    """
    if not raw:
        return (None, 0.0, "empty model response")
    text = raw.strip()
    if text.startswith("```"):
        nl = text.find("\n")
        if nl > 0:
            text = text[nl + 1:]
        if text.endswith("```"):
            text = text.rsplit("```", 1)[0]
    s = text.find("{")
    e = text.rfind("}")
    if s < 0 or e <= s:
        return (None, 0.0, "no JSON object in response")
    try:
        data = json.loads(text[s:e + 1])
    except json.JSONDecodeError as exc:
        return (None, 0.0, f"json decode error: {exc}")
    matched = data.get("matched_thread_ts")
    if matched is not None and not isinstance(matched, str):
        matched = str(matched)
    try:
        conf = float(data.get("confidence", 0.0))
    except (TypeError, ValueError):
        conf = 0.0
    conf = max(0.0, min(1.0, conf))
    reason = str(data.get("reason") or "").strip()
    return (matched or None, conf, reason)


def route_topic(
    new_text: str,
    candidates: list[dict],
    *,
    source_channel_id: Optional[str] = None,
    source_channel_type: Optional[str] = None,
    source_num_members: Optional[int] = None,
    haiku_call: Callable[..., Optional[str]] | None = None,
    timeout_sec: float = ROUTER_TIMEOUT_SEC,
    new_author: str = "the user",
    requester: Optional[str] = None,
    store=None,
) -> RouteDecision:
    """Decide whether `new_text` continues one of `candidates` or starts a new thread.

    Args:
      new_text: the user's incoming DM body (already stripped of bot mentions)
      candidates: list of dicts, each like:
        {
          "thread_ts": "1778097041.123",
          "channel_id": "<channel id>",   # REQUIRED when source_channel_id is set
          "last_topic_summary": "Quarterly planning",
          "recent_messages": [
            {"author": "a member", "text": "...", "bot": False},
            {"author": "Neo", "text": "...", "bot": True},
            ...  # last 5-10
          ],
        }
      new_author: display name of whoever sent `new_text`, for the prompt's
        "New DM from ..." header. Defaults to "the super admin" (the single-user
        behaviour); bot.py resolves the Slack uid and passes the real one.
      source_channel_id: channel the new DM was posted in. When set,
        candidates from a different channel are filtered out BEFORE the
        Haiku call. Slack doesn't allow cross-channel thread
        continuation (chat.getPermalink rejects it), so routing across
        channels would produce a dead "thread <ts>" reply visible to
        other participants. See
        bugs/router-no-cross-channel-redirect-in-shared.md.
      source_channel_type: 'im' | 'mpim' | 'private_channel' | 'group'.
        Combined with source_num_members to raise the redirect threshold
        in shared rooms (other humans in the conversation).
      source_num_members: count of humans + bot in the source channel.
      haiku_call: injected for tests. Signature (prompt: str, *, timeout_sec)
                  -> raw_text | None. Defaults to a real Anthropic SDK call.
      timeout_sec: hard cap on Haiku.

    Returns RouteDecision. Never raises — on failure, action="new" with
    confidence 0.
    """
    text = (new_text or "").strip()
    if not text:
        return RouteDecision(
            action="new", thread_ts=None, confidence=0.0,
            reason="empty message", candidates=candidates,
        )

    # Hard override: when the super admin explicitly asks for a new thread, the
    # router never gets to override that with a topic match. In one
    # regression a message starting "new thread:" was merged by the Haiku
    # router into an existing thread anyway (acknowledging the override in its own
    # reasoning before ignoring it). This pre-LLM regex saves the API
    # cost AND prevents the prompt from second-guessing the explicit
    # instruction.
    if _explicit_new_thread_request(text):
        return RouteDecision(
            action="new", thread_ts=None, confidence=0.99,
            reason="explicit new-thread request from user (override)",
            candidates=candidates,
        )

    # Same-channel filter. Cross-channel candidates are categorically
    # ineligible regardless of topical match because Slack rejects
    # cross-channel thread continuation (chat.getPermalink fails, the
    # other channel's members can't even see the target thread). Apply
    # BEFORE Haiku so we save the round-trip when no eligible candidates
    # remain. See bugs/router-no-cross-channel-redirect-in-shared.md
    # (regression).
    if source_channel_id:
        candidates = [
            c for c in candidates
            if c.get("channel_id") == source_channel_id
        ]

    if not candidates:
        return RouteDecision(
            action="new", thread_ts=None, confidence=0.0,
            reason="no open candidate threads", candidates=[],
        )

    valid_ts = {c.get("thread_ts") for c in candidates if c.get("thread_ts")}
    prompt = _build_user_prompt(text, candidates, new_author)
    call = haiku_call or (
        # The routing call is FOR the person who sent the new message.
        lambda p, *, timeout_sec=timeout_sec: _default_haiku_call(
            p, timeout_sec=timeout_sec, requester=requester, store=store)
    )
    try:
        raw = call(prompt, timeout_sec=timeout_sec)
    except TypeError:
        # Older haiku_call signature (positional only) — call without kwargs
        raw = call(prompt)  # type: ignore[misc]
    except Exception as exc:
        log.warning("topic_router: haiku_call raised: %s", exc)
        raw = None

    matched, conf, reason = _parse_haiku_response(raw or "")

    # Guardrail: model occasionally hallucinates a thread_ts not in the
    # candidate list. Treat that as "new" rather than route to a bogus ts.
    if matched is not None and matched not in valid_ts:
        log.warning(
            "topic_router: model returned thread_ts=%r not in candidates; "
            "falling back to new", matched,
        )
        return RouteDecision(
            action="new", thread_ts=None, confidence=0.0,
            reason=f"model hallucinated thread_ts {matched!r}",
            candidates=candidates,
        )

    if matched is None:
        return RouteDecision(
            action="new", thread_ts=None, confidence=conf,
            reason=reason or "model returned no match",
            candidates=candidates,
        )

    # Tighten the redirect threshold in shared rooms. The "ask" band is
    # collapsed too — surfacing options to a channel where
    # several people see the message is more confusing than
    # quietly starting a fresh thread.
    if _is_shared_multi_user_room(source_channel_type, source_num_members):
        threshold_existing = THRESHOLD_EXISTING_SHARED
        threshold_ask = THRESHOLD_EXISTING_SHARED
    else:
        threshold_existing = THRESHOLD_EXISTING
        threshold_ask = THRESHOLD_ASK

    action = _classify(
        conf,
        threshold_existing=threshold_existing,
        threshold_ask=threshold_ask,
    )
    if action == "new":
        return RouteDecision(
            action="new", thread_ts=None, confidence=conf,
            reason=reason or "below match threshold",
            candidates=candidates,
        )
    return RouteDecision(
        action=action, thread_ts=matched, confidence=conf,
        reason=reason, candidates=candidates,
    )


def route_message(
    new_text: str,
    candidates: list[dict],
    *,
    identity_key: Optional[str] = None,
    surface: str = "",
    same_scope_id: Optional[str] = None,
    scope_type: Optional[str] = None,
    scope_num_members: Optional[int] = None,
    haiku_call: Callable[..., Optional[str]] | None = None,
    timeout_sec: float = ROUTER_TIMEOUT_SEC,
    requester: Optional[str] = None,
    store=None,
) -> RouteDecision:
    """Surface-neutral front door to :func:`route_topic`.

    Every Neo surface (Slack, web, voice, Teams) routes a new inbound
    message through THIS function so the continue/ask/new decision is the exact
    same code everywhere — only candidate-gathering and acting on the decision
    are surface-specific (thin adapters in each surface).

    The routing DECISION is byte-for-byte ``route_topic`` (its thresholds,
    explicit-new-thread regex override, shared-room elevation, and hallucination
    guard). ``route_message`` only renames the candidate keys to a surface-neutral
    shape and threads context through — it adds ZERO new LLM logic.

    Args:
      new_text: the inbound message body (mentions/wakewords already stripped).
      candidates: prior threads/tasks in a surface-neutral shape::

          {
            "thread_id": "<opaque continuation token for THIS surface>",
            "title": "...",                # optional
            "summary": "...",              # short topic summary
            "last_ts": <sortable>,         # optional, freshest-first ordering
            "scope_id": "<same keyspace as same_scope_id>",  # optional
            "recent_messages": [...],      # optional richer context
          }

        ``thread_id`` is opaque: a Slack ``thread_ts`` for Slack, ``str(task_number)``
        for web/teams, a session anchor for voice. The core never parses it; each
        surface reads :attr:`RouteDecision.thread_ts` back into its OWN keyspace.
      identity_key: phone | email | teams-id | slack-user. Logging/scoping only —
        does not drive the decision (candidates are already identity-scoped by the
        adapter that gathered them).
      surface: "slack" | "web" | "voice" | "teams" — adapter tag, for logging.
      same_scope_id: when set, candidates from a different scope are dropped before
        the LLM (maps to ``source_channel_id``). Leave ``None`` for surfaces whose
        store is already identity-scoped (web/voice/teams) — passing a non-scope
        value here would silently drop every candidate.
      scope_type / scope_num_members: shared-room threshold inputs (Slack).
      haiku_call / timeout_sec: forwarded verbatim (test seam + hard cap).

    Returns the unchanged :class:`RouteDecision`. Never raises (``route_topic``
    fails safe to ``action="new"``).

    NOTE on event loops: ``route_topic`` makes a BLOCKING Haiku call. Sync surfaces
    (Slack) may call this directly; async surfaces (web/voice/teams) MUST offload it
    with ``asyncio.to_thread`` + ``asyncio.wait_for`` so it never stalls the loop.
    """
    core_candidates: list[dict] = []
    for c in candidates:
        thread_id = c.get("thread_id") or c.get("thread_ts")
        core_candidates.append(
            {
                "thread_ts": thread_id,
                "channel_id": c.get("scope_id") or same_scope_id,
                "last_topic_summary": c.get("summary") or c.get("title"),
                "recent_messages": c.get("recent_messages") or [],
            }
        )

    decision = route_topic(
        new_text,
        core_candidates,
        source_channel_id=same_scope_id,
        source_channel_type=scope_type,
        source_num_members=scope_num_members,
        haiku_call=haiku_call,
        timeout_sec=timeout_sec,
        requester=requester,
        store=store,
    )
    log.info(
        "route_message surface=%s identity=%s action=%s thread=%s conf=%.2f",
        surface or "?",
        identity_key or "?",
        decision.action,
        decision.thread_ts,
        decision.confidence,
    )
    return decision


# --- Web candidate gathering ------------------------------------------------
# Previously, the web adapter described each of the 50 most recent tasks by
# its one-line summary alone. A thread whose summary did not cover every topic in it
# (a second topic built mid-thread under an old summary)
# was unmatchable however good the model was, and was invisible entirely if it
# fell outside the 50 newest. The input was the problem, not the threshold.
_STOPWORDS = frozenset(
    "the and for with that this what when where which who whom how why was were "
    "are our your you did does done has have had from into about just not but "
    "any all can could would should its it's thread task happened doing".split()
)
_MAX_RECENT = 50
_MAX_SEARCH_HITS = 8
_MAX_TOTAL = 58


def _search_query(text: str) -> str:
    toks = [t for t in re.split(r"\W+", (text or "").lower())
            if len(t) >= 3 and t not in _STOPWORDS]
    return " ".join(toks[:16])


def build_web_candidates(store, body: str, *, exclude_task: int | None = None) -> list[dict]:
    """Surface-neutral candidates (for :func:`route_message`) for a web thread's
    opening message. ``store`` MUST be the requester's owner-scoped store: both
    list_recent_tasks and search_tasks_fts apply the tenant predicate in SQL, so
    another owner's task can never enter the set. Each candidate carries the
    ai_title, the summary, a digest of the thread's latest human messages, and,
    for search hits, the excerpt that matched. Never raises."""
    try:
        recent = [t for t in store.list_recent_tasks(limit=_MAX_RECENT)
                  if t.get("task_number") != exclude_task]
    except Exception:  # noqa: BLE001
        recent = []
    hits: list[dict] = []
    q = _search_query(body)
    if q:
        try:
            hits = [h for h in store.search_tasks_fts(q, limit=_MAX_SEARCH_HITS * 3)
                    if h.get("task_number") != exclude_task]
        except Exception:  # noqa: BLE001 — additive; recency set still stands
            hits = []
    ordered: list[dict] = []
    seen: set = set()
    # Search hits first: they are the ones recency alone would have missed, and
    # a cut for prompt size should fall on the recency tail.
    for t in hits[:_MAX_SEARCH_HITS] + recent:
        n = t.get("task_number")
        if n is None or n in seen:
            continue
        seen.add(n)
        ordered.append(t)
    ordered = ordered[:_MAX_TOTAL]
    heads: dict = {}
    try:
        base = getattr(store, "_base", store)
        heads = base.recent_human_message_heads([t["task_number"] for t in ordered])
    except Exception:  # noqa: BLE001
        heads = {}
    out = []
    for t in ordered:
        n = t["task_number"]
        title = (t.get("ai_title") or "").strip()
        summary = (t.get("summary") or t.get("user_message") or "").strip()
        msgs = [{"author": "user", "text": h} for h in heads.get(n, [])]
        snip = (t.get("match_snippet") or "").strip()
        if snip:
            msgs.append({"author": "user", "text": f"[matched: {snip[:200]}]"})
        out.append({
            "thread_id": str(n),
            "title": (title or summary)[:80],
            "summary": (f"{title}: {summary}" if title else summary)[:300],
            "last_ts": t.get("last_active_at"),
            "recent_messages": msgs,
        })
    return out
