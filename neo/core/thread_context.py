"""The ONE thread-context builder — shared by every Neo surface.

Neo runs the same brain and the same system prompt on Slack, web, Teams, voice
and email. But historically each surface built the model's *memory* differently:
Slack `--resume`d a persistent (bloating) Claude session; the web ran stateless
and injected only the last 30 messages (dropping the original ask). Same
question, different memory, different answer — a real defect (in one case
one surface confabulated "I lost the themes" while another had lost the spec).

This module fixes that. Every surface runs **stateless** and calls
`build_thread_context(...)` to assemble the prompt:

    [rolling summary of older turns] + [recent turns verbatim] + [latest message]

Bounded size, the founding spec/invariants preserved forever, identical logic
everywhere. Callers differ only in HOW they fetch messages (Slack API vs the
`vulcan_thread_messages` table) — they normalize to `{author, text}` and pass
them here. Surface is a parameter, nothing more.

The rolling summary is CACHED per thread (`store.thread_summaries`) and only
regenerated every few turns, so a long thread doesn't pay a summarization cost
each message. Summarization uses a fast model via the Anthropic API and fails
OPEN (falls back to keeping the opening turns verbatim) — it can never break a
turn.
"""
from __future__ import annotations

import time
import logging
import threading
from typing import Any, Callable, Optional

from neo.core import intelligence

from neo.core import context_compact

log = logging.getLogger("neo.thread_context")

# How many of the most recent turns to include verbatim. Everything older is
# folded into the rolling summary. Tunable per surface via build_thread_context.
DEFAULT_RECENT_N = 16
# Regenerate the cached summary once this many new "older" messages have
# accumulated since it was last built — amortizes the summarization cost.
SUMMARY_REFRESH_EVERY = 8


# Author ids that mean Neo itself, not a human. 'reminder' rows are Neo's own
# scheduled pings; 'vulcan' is the system author the web surface writes — the
# render path and the self-chain scan in routes/tasks.py both already read it
# as non-human. Both used to flatten to "the super admin" along with everybody else,
# which labelled Neo's own rows as his.
ECHO_AUTHOR_IDS = ("echo", "assistant", "bot", "echobot", "reminder", "vulcan")


def normalize(
    author: str | None, text: str | None, *, display: str | None = None,
) -> Optional[dict]:
    """Coerce one raw message into the shared `{author, text}` shape, or None to
    drop it (empty).

    The author is rendered as 'Neo' for Neo's own rows and as the REAL human
    otherwise. This used to collapse every non-Neo author to the literal
    "the super admin" — fine when Neo had one user, a correctness bug the moment a task
    has more than one: in a task with several participants, Neo reported
    Jordan's "I have retriggered it" as something *the super admin* had done.

    ``display`` is the caller's resolved display name (the web caller resolves
    ``vulcan_thread_messages.author`` emails through the user table). With no
    display we pass the raw author through AS IS — an email is honest, and far
    better than naming the wrong person.

    INVARIANT: a rendered author is never a DIFFERENT real person than the one
    who wrote the message. "the super admin" is produced only for an author that is
    unknown/legacy (the single-user rows that predate real authors) or that
    literally says the legacy author label.
    """
    body = (text or "").strip()
    if not body:
        return None
    return {"author": feed_author(author, display=display), "text": body}


def feed_author(
    author: str | None, *, bot: bool = False, display: str | None = None,
) -> str:
    """Render ONE author for a model-facing feed — the shared rule behind
    :func:`normalize`, reusable by the feeds that carry a ``bot`` flag instead
    of a Neo author id (``recall_summary``'s thread recaps and
    ``topic_router``'s candidate messages, which both built their own label and
    so kept saying "the super admin" after normalize stopped).

    Same invariant as :func:`normalize`: Neo's own rows read "Neo", a human
    reads as THEMSELVES, and "the super admin" comes out only for an author that is
    unknown/legacy or literally says the legacy author label. ``bot`` decides what an EMPTY
    author means — Neo's row when the feed flagged it as the bot's, the
    legacy single-user human otherwise.
    """
    raw = (author or "").strip()
    if raw.lower() in ECHO_AUTHOR_IDS:
        return "Echo"
    # Cross-task agent post ("task:<n>"): with no resolved display, still make
    # clear another thread's agent wrote it, never a person.
    if raw.lower().startswith("task:") and raw[5:].isdigit() and not (display or "").strip():
        return f"Task {int(raw[5:])} (agent)"
    who = (display or "").strip() or raw
    # Legacy single-user back-compat: bare legacy author label (and rows with no author at
    # all) are the super admin's. Every other author renders as itself.
    if not who:
        return "Echo" if bot else _owner()
    if who.lower() == _owner().lower():
        return _owner()
    return who



def _owner() -> str:
    from neo.core.branding import owner_label
    return owner_label()


# The trailing scaffold marker is PARSED back out downstream
# (the web app's neo_aggregator.clean_user_text and reconcile._norm) with
# ``Latest message from [^\n:]{1,80}:``. Keep every name we stamp inside that
# shape, so a display name carrying a colon or a newline can never produce a
# marker its own parsers cannot find.
_MARKER_NAME_MAX = 80


def marker_name(author: str | None) -> str:
    """Author name as it may appear in the scaffold marker. Empty → 'the super admin'."""
    who = (author or "").replace("\n", " ").replace("\r", " ").replace(":", " ")
    who = " ".join(who.split())[:_MARKER_NAME_MAX].strip()
    return who or _owner()


_marker_name = marker_name  # legacy private alias


def _render(messages: list[dict]) -> str:
    return "\n\n".join(f"{m['author']}: {m['text']}" for m in messages)


def build_thread_context(
    messages: list[dict],
    latest_text: str,
    *,
    surface: str,
    recent_n: int = DEFAULT_RECENT_N,
    older_summary: Optional[str] = None,
    work_state: Optional[str] = None,
    pinned: Optional[str] = None,
    latest_author: str = "",
) -> str:
    """Assemble the stateless prompt for one turn. PURE + deterministic.

    ``messages``: the PRIOR conversation, oldest first, already normalized to
    ``{author, text}`` and EXCLUDING the latest message. ``latest_text``: the
    new user message. ``older_summary``: a summary of the turns before the recent
    window (from :func:`rolling_summary`); when absent we still preserve the
    OPENING turn verbatim so the founding ask/invariants never fall out.
    ``work_state``: the compact work-ledger block (from
    ``work_state.build_state_block``) listing artifacts already read/edited/
    fetched this task, so the turn skips redundant re-reads. Both are optional
    and additive — a missing block just means less context, never a broken turn.
    ``pinned``: the F4 deterministic PINNED block (from
    ``context_compact.build_pinned_block``) — exact facts (original ask, card
    ids + statuses, pending approvals) spliced between the summary and the
    recents so they survive by construction rather than by summary luck.

    ``latest_author``: who wrote ``latest_text``, for the trailing
    ``Latest message from <who>:`` marker. Defaults to "the super admin", which keeps the
    scaffold byte-identical for callers that do not resolve a sender yet.

    With ``ECHO_CONTEXT_COMPACT`` off — the default — ``pinned`` is '' and the
    elision pass is an identity transform, so this returns byte-for-byte what
    it returned before F4.
    """
    msgs = [m for m in messages if m.get("text")]
    latest = (latest_text or "").strip()
    ws = (work_state or "").strip()
    marker = f"---\nLatest message from {marker_name(latest_author)}:\n"

    if not msgs:
        # Even a first turn can carry a work ledger (a task resumed with no prior
        # chat turns but with recorded tool activity).
        if ws:
            return f"{ws}\n\n{marker}{latest}"
        return latest

    pin = (pinned or "").strip()

    if len(msgs) <= recent_n:
        # The whole thread is the window, so msgs[0] IS the original ask —
        # protect_first keeps it verbatim no matter how long it is.
        history = _render(context_compact.elide_recents(msgs, protect_first=True))
        head = "Prior conversation in this thread (oldest first), for context:\n\n" + history
        parts = [head]
        if pin:
            parts.append(pin)
        if ws:
            parts.append(ws)
        parts.append(f"{marker}{latest}")
        return "\n\n".join(parts)

    recent = context_compact.elide_recents(msgs[-recent_n:])
    parts = ["Prior conversation in this thread, for context.\n"]

    if older_summary and older_summary.strip():
        parts.append(
            "Summary of EARLIER turns (established, already-done work — honor "
            "every constraint it states):\n" + older_summary.strip()
        )
    else:
        # No summary available → still preserve the ORIGINAL ask so invariants
        # stated at the start don't get truncated away (the failure).
        opening = msgs[0]
        omitted = len(msgs) - recent_n - 1
        parts.append(f"Original request:\n{opening['author']}: {opening['text']}")
        if omitted > 0:
            parts.append(f"[… {omitted} earlier turn(s) omitted for length …]")

    if pin:
        parts.append(pin)
    if ws:
        parts.append(ws)
    parts.append("Most recent turns (verbatim):\n" + _render(recent))
    parts.append(f"{marker}{latest}")
    return "\n\n".join(parts)


# Most characters of rendered history we hand the summarizer in ONE call.
# This used to be applied as `_render(older)[:24000]` — a HEAD truncation of
# the whole older history, so once a thread's pre-window history passed ~24K
# chars everything after that point was invisible to the summarizer forever.
# A constraint stated mid-thread (older than the verbatim window, past the
# head cut) then appeared in NEITHER the summary nor the recents: the
# bug class, latent at scale. The cap now bounds ONE model call, and
# summarize_older folds successive windows forward instead of dropping them.
SUMMARY_INPUT_CAP = 24000


def _chunk_messages(messages: list[dict], cap: int) -> list[list[dict]]:
    """Split messages (oldest first) into consecutive groups whose rendered
    size each fits ``cap``. A single message bigger than the cap becomes its
    own group — the model call head-truncates THAT message, but nothing after
    it is lost, which is the whole point."""
    groups: list[list[dict]] = []
    cur: list[dict] = []
    size = 0
    for m in messages:
        # +len(author)+4 ≈ the "Author: " prefix and the blank-line join.
        cost = len(m.get("text") or "") + len(m.get("author") or "") + 4
        if cur and size + cost > cap:
            groups.append(cur)
            cur, size = [], 0
        cur.append(m)
        size += cost
    if cur:
        groups.append(cur)
    return groups


# --- failure classification + backoff ---------------------------------------
# After a rate-limit error, or once a key is past its usage limit, every turn
# of every long thread would ask again. A failure now parks summary
# calls FOR THAT REQUESTER (whose credential it was) for a while; meanwhile
# rolling_summary serves the verbatim fallback below without calling at all.
RATE_LIMIT_BACKOFF_SECS = 120
USAGE_LIMIT_BACKOFF_SECS = 3600
OTHER_FAILURE_BACKOFF_SECS = 60
# Biggest verbatim fallback block handed to the model instead of a summary.
FALLBACK_CHARS = 12000
FALLBACK_MSG_CHARS = 1500

_COOLDOWN: dict[str, tuple[float, str]] = {}
_COOLDOWN_LOCK = threading.Lock()


def _now() -> float:
    return time.time()


def _reset_cooldowns() -> None:
    with _COOLDOWN_LOCK:
        _COOLDOWN.clear()


def _cooldown_key(requester: Optional[str], system_job: Optional[str]) -> str:
    return (requester or "").strip().lower() or f"job:{system_job or ''}"


def _classify_failure(e: BaseException) -> tuple[str, float]:
    """(human reason, seconds to back off) for a failed summary call."""
    msg = str(e) or e.__class__.__name__
    low = msg.lower()
    status = getattr(e, "status_code", None)
    if "usage limit" in low:
        return ("the API key has reached its usage limit", USAGE_LIMIT_BACKOFF_SECS)
    if status == 429 or "rate_limit" in low or "429" in low:
        wait = float(RATE_LIMIT_BACKOFF_SECS)
        try:
            hdrs = getattr(getattr(e, "response", None), "headers", None) or {}
            ra = hdrs.get("retry-after")
            if ra is not None:
                wait = max(1.0, min(float(ra), 3600.0))
        except Exception:  # noqa: BLE001
            pass
        return ("rate limit (429)", wait)
    if status in (401, 403):
        return (f"credential refused ({status})", OTHER_FAILURE_BACKOFF_SECS)
    return (f"summary call failed: {msg[:120]}", OTHER_FAILURE_BACKOFF_SECS)


def _cooling(key: str) -> Optional[str]:
    with _COOLDOWN_LOCK:
        hit = _COOLDOWN.get(key)
        if hit is None:
            return None
        until, reason = hit
        if _now() >= until:
            _COOLDOWN.pop(key, None)
            return None
        return reason


def _park(key: str, reason: str, secs: float) -> None:
    with _COOLDOWN_LOCK:
        _COOLDOWN[key] = (_now() + secs, reason)


def summarize_older(
    older_messages: list[dict], *, model: Optional[str] = None,
    prev_summary: str = "",
    requester: Optional[str],
    system_job: Optional[str] = None,
    store: Any = None,
    status: Optional[dict] = None,
) -> str:
    """Fast, invariant-focused summary of the older turns. Uses the Anthropic
    API directly (a small model — cheap + quick, not a full brain spawn). Fails
    OPEN: returns '' on any error so the caller degrades to opening-verbatim.

    INCREMENTAL: ``prev_summary`` (the cached summary as of the stored
    ``upto_count`` watermark) is carried into the call and ``older_messages``
    is then only the DELTA since that watermark — so the per-call cap bounds a
    handful of new turns instead of the whole thread. A history that exceeds
    the cap in one call (the cold first build of a long thread) is folded
    forward window by window rather than head-truncated away.

    Fails open at every step: a failed call returns the best summary we had
    (``prev_summary``, possibly ''), never a partial lie and never a raise.
    ``status`` (optional dict) receives ``error`` — a short human reason —
    whenever the summary could not be brought up to date, so the caller can
    SAY so instead of hiding it. While a requester is backing off after a
    failure, no call is made at all."""
    prev = (prev_summary or "").strip()
    if not older_messages:
        return prev
    key = _cooldown_key(requester, system_job)
    parked = _cooling(key)
    if parked:
        if status is not None:
            status["error"] = f"{parked}; backing off"
        return prev
    # The shared engine owns the credential (the router's Decision) and the
    # model. There is no injected-client seam: a test patches
    # intelligence._cached, and the spend below is recorded either way.
    try:
        client, decision = intelligence._cached(
            "sync", None, requester, system_job=system_job, store=store)
    except Exception as e:  # noqa: BLE001
        if status is not None:
            status["error"] = f"no summary credential: {str(e)[:120]}"
        return prev
    if client is None:
        if status is not None:
            status["error"] = "no summary credential"
        return prev

    system = (
        "Summarize this earlier portion of an ongoing work thread so a later "
        "turn can continue WITHOUT re-reading it and WITHOUT undoing anything. "
        "Capture, tersely: the original request/goal; every decision and "
        "CONSTRAINT/INVARIANT the user set (things that must NOT be broken — "
        "'keep X', 'don't touch Y'); the current state of any code/repo/files/"
        "branches; open threads and what's next; and any URLs/IDs/names in play. "
        "Omitting a constraint means it gets violated, so keep all of them. "
        "Output only the summary, as compact labeled lines. When a SUMMARY SO "
        "FAR is given, MERGE the new turns into it and re-state every "
        "constraint it already carries — the earlier text is gone after this."
    )
    summary = prev
    for chunk in _chunk_messages(older_messages, SUMMARY_INPUT_CAP):
        convo = _render(chunk)[:SUMMARY_INPUT_CAP]
        if summary:
            convo = (
                "SUMMARY SO FAR (earlier turns, already folded in):\n"
                + summary
                + "\n\n---\nNEW TURNS since that summary:\n"
                + convo
            )
        try:
            _m = model or intelligence.model_for("thread_summary")
            # THE one sync call site (it ledgers, like every other Claude call)
            # — one row per window (each response gets its own
            # attempt sub-id in intelligence._record).
            resp = intelligence._create(
                client, decision, "thread_summary", _m,
                dict(model=_m, max_tokens=900, system=system,
                     messages=[{"role": "user", "content": convo}]),
                store=store)
            text = " ".join(
                b.text for b in resp.content if getattr(b, "type", None) == "text"
            ).strip()
        except Exception as e:  # noqa: BLE001
            reason, secs = _classify_failure(e)
            _park(key, reason, secs)
            log.warning("thread_context: summarize_older failed (%s; backing off %ds): %s",
                        reason, int(secs), e)
            if status is not None:
                status["error"] = reason
            return summary  # fail open on the best summary we already have
        if not text:
            return summary
        summary = text
    return summary


# Summary refreshes already running somewhere in this process, by thread key:
# a deferred refresh must not be started twice for one thread when two cold
# turns land close together (the second would redo the first's Haiku call).
_REFRESH_INFLIGHT: set[str] = set()
_REFRESH_LOCK = threading.Lock()


def _refresh_summary(store: Any, thread_key: str, older: list[dict], *,
                     upto: int, summary: str, model: Optional[str],
                     requester: Optional[str],
                     status: Optional[dict] = None) -> str:
    """The refresh itself — incremental from the watermark when the cached
    summary describes a prefix of ``older``, a full chunk-folded rebuild
    otherwise. Returns the summary to use (the old one when nothing new was
    learned or the call failed) and stores a changed one with its watermark.
    ``status['error']`` is set when the summary could not be brought up to
    date; nothing is stored then (a half-folded summary stored against the
    full watermark would claim turns it never saw)."""
    st: dict = status if status is not None else {}
    older_count = len(older)
    if summary and 0 < upto <= older_count:
        fresh = summarize_older(older[upto:], model=model, prev_summary=summary,
                                requester=requester, store=store, status=st)
    else:
        fresh = summarize_older(older, model=model,
                                requester=requester, store=store, status=st)
    if st.get("error"):
        with _REFRESH_LOCK:
            _LAST_FAILURE[thread_key] = st["error"]
        log.warning("thread_context: summary for %s not refreshed (%s); serving "
                    "%s plus the uncovered turns verbatim", thread_key, st["error"],
                    "the cached summary" if summary else "no summary")
        return summary
    with _REFRESH_LOCK:
        _LAST_FAILURE.pop(thread_key, None)
    if not fresh or fresh == summary:
        # A no-op delta → keep what we had; don't move the watermark.
        return summary
    try:
        import time as _time
        store.set_thread_summary(thread_key, fresh, older_count, int(_time.time()))
    except Exception:  # noqa: BLE001
        pass
    return fresh


# Last refresh failure per thread key (cleared by the next success), so a
# turn served from the cache after a failed BACKGROUND refresh still says so.
_LAST_FAILURE: dict[str, str] = {}


def _clip(text: str, cap: int) -> str:
    text = text or ""
    if len(text) <= cap:
        return text
    return text[:cap].rstrip() + f" […{len(text) - cap} chars cut]"


def _verbatim_turns(msgs: list[dict], *, keep_first: bool) -> tuple[str, int]:
    """Render ``msgs`` verbatim within FALLBACK_CHARS: the first one when
    ``keep_first`` (the opening ask), then as many of the NEWEST as fit.
    Returns (text, number of messages left out)."""
    msgs = [m for m in msgs if m.get("text")]
    if not msgs:
        return "", 0

    def one(m: dict) -> str:
        return f"{m.get('author') or 'unknown'}: {_clip(m['text'], FALLBACK_MSG_CHARS)}"

    head: list[str] = []
    budget = FALLBACK_CHARS
    rest = msgs
    if keep_first:
        first = one(msgs[0])
        head, budget, rest = [first], budget - len(first) - 2, msgs[1:]
    tail: list[str] = []
    for m in reversed(rest):
        line = one(m)
        if budget - len(line) - 2 < 0:
            break
        tail.append(line)
        budget -= len(line) + 2
    tail.reverse()
    omitted = len(rest) - len(tail)
    lines = head + ([f"[… {omitted} turn(s) not shown …]"] if omitted else []) + tail
    return "\n\n".join(lines), omitted


def _with_uncovered(summary: str, older: list[dict], covered: int,
                    failure: Optional[str]) -> str:
    """The summary PLUS every older turn it does not cover yet, so nothing
    between the summary's watermark and the recent window falls out, and a
    failure is SAID, not hidden. Identity when the summary is current and
    nothing failed."""
    covered = max(0, min(covered, len(older))) if summary else 0
    gap = older[covered:]
    if not gap:
        return summary
    body, omitted = _verbatim_turns(gap, keep_first=not summary)
    if not body:
        return summary
    lookup = (" Read the rest with `neo store messages` for this task if "
              "something earlier seems missing.")
    if summary:
        note = "Turns since that summary (not folded in yet, verbatim):"
        if failure:
            note = (f"⚠ The summary above is out of date ({failure}). " + note)
        if omitted:
            note += f" {omitted} of them are not shown." + lookup
        return f"{summary}\n\n{note}\n{body}"
    note = (f"⚠ Summary of earlier turns unavailable ({failure or 'not built'}). "
            "The earlier turns are shown verbatim instead.")
    if omitted:
        note += f" {omitted} turn(s) are not shown." + lookup
    return f"{note}\n{body}"


def rolling_summary(
    store: Any, thread_key: str, messages: list[dict], *,
    recent_n: int = DEFAULT_RECENT_N, refresh_every: int = SUMMARY_REFRESH_EVERY,
    model: Optional[str] = None,
    defer: Optional[Callable[[Callable[[], None]], bool]] = None,
    stats: Optional[dict] = None,
    requester: Optional[str] = None,
) -> str:
    """Return a cached summary of the turns BEFORE the recent window, refreshing
    it only every ``refresh_every`` new older messages so long threads don't pay
    a summarization cost every turn. ``store`` needs
    get_thread_summary/set_thread_summary.

    NOTHING OLDER IS DROPPED SILENTLY (audit). The cached summary
    covers ``older[:upto]``; the turns ``older[upto:]`` are outside the
    recent window too, so they are appended VERBATIM after the summary until a
    refresh folds them in. When no summary can be built (rate limit, a key out
    of credit, no credential), the older turns come back verbatim — the
    opening ask plus the newest that fit — under a "⚠ Summary of earlier
    turns unavailable (<reason>)" line, and anything still left out is
    counted. The result is '' only when the thread is short enough that the
    recent window holds all of it.

    ``defer``: a hook that takes the refresh as a zero-arg
    callable and returns True if it will run it LATER, off this call's
    critical path. When a cached summary exists and a refresh is due, the
    cached text (plus the uncovered turns, verbatim) is returned at once and
    the refresh runs in the background. Measured on prod: a cold turn's
    context build was 12–15 s whenever this refresh ran inline (one Haiku
    call over the delta) and 90–400 ms otherwise, for the same threads. The
    very first summary of a thread (no cache) still builds inline.

    ``stats`` (optional dict) receives ``summary``: one of "none" (thread
    too short), "cached" (fresh enough), "deferred" (served from cache,
    refresh scheduled), "refreshed" (built inline), "kept" (inline refresh
    learned nothing), "inflight" (a refresh is already running), "failed"
    (the summary could not be brought up to date — ``summary_error`` names
    why).
    """
    if len(messages) <= recent_n:
        if stats is not None:
            stats["summary"] = "none"
        return ""
    older = messages[:-recent_n]
    older_count = len(older)
    try:
        cached = store.get_thread_summary(thread_key) or {}
    except Exception:  # noqa: BLE001
        cached = {}
    upto = int(cached.get("upto_count") or 0)
    summary = cached.get("summary") or ""
    with _REFRESH_LOCK:
        last_failure = _LAST_FAILURE.get(thread_key)

    def _serve(label: str, text: str, covered: int, failure: Optional[str]) -> str:
        if stats is not None:
            stats["summary"] = label
            if failure:
                stats["summary_error"] = failure
        return _with_uncovered(text, older, covered, failure)

    if summary and (older_count - upto) < refresh_every:
        # fresh enough — cheap path (a stale background failure is still said)
        return _serve("cached", summary, upto, last_failure)

    with _REFRESH_LOCK:
        running = thread_key in _REFRESH_INFLIGHT
    if summary and running:
        # Someone is already folding the delta in; serve what we have.
        return _serve("inflight", summary, upto, last_failure)

    if summary and defer is not None:
        def _later() -> None:
            with _REFRESH_LOCK:
                _REFRESH_INFLIGHT.add(thread_key)
            try:
                _refresh_summary(store, thread_key, older, upto=upto,
                                 summary=summary, model=model,
                                 requester=requester)
            except Exception:  # noqa: BLE001 — a background refresh never surfaces
                pass
            finally:
                with _REFRESH_LOCK:
                    _REFRESH_INFLIGHT.discard(thread_key)

        accepted = False
        try:
            accepted = bool(defer(_later))
        except Exception:  # noqa: BLE001 — a broken scheduler → inline, as before
            accepted = False
        if accepted:
            return _serve("deferred", summary, upto, last_failure)

    status: dict = {}
    fresh = _refresh_summary(store, thread_key, older, upto=upto,
                             summary=summary, model=model,
                             requester=requester, status=status)
    if status.get("error"):
        return _serve("failed", summary, upto, status["error"])
    if fresh != summary:
        return _serve("refreshed", fresh, older_count, None)
    return _serve("kept", summary, upto, None)
