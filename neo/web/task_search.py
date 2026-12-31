"""Semantic task search.

A substring filter misses the point — "the Acme deal", "logo work", or
"who owes me follow-ups" should find the right tasks by MEANING. So we hand the
candidate tasks + the query to a fast model (Haiku) and let it rank by semantic
relevance. Falls back to a substring match if the API is unavailable.

TWO STAGES, not one. Candidates come from SQLite FTS5 (BM25, relevance-ranked
over the whole corpus) unioned with the legacy keyword pool and recent tasks;
the model then reranks that set. Previously, there was no retrieval stage
at all — the "search" was a rerank of at most 200 recency-ordered loose
keyword matches, and anything outside that window was invisible however good
the model was.

Candidate text is ai_title + match_snippet + user_message + summary. The
title joined later (the title-match bug): a web thread's user_message is
often the placeholder "New conversation" and the summary drifts to the
latest sub-topic, so the sticky title is frequently the only field that
names what the thread is about. match_snippet makes the search cover the
full text of the entire thread: retrieval also
matches every message BODY in the thread (storage msgs_fts), and the
matching excerpt rides along so the ranker can see why a thread matched
even when its header text never mentions the topic.

Ranking is one plain Messages call with no tools, so it runs in-process in
the web app (unlike the SDK brain). The reply is schema-constrained
(``intelligence.complete_json``), so an unparseable answer can no longer
masquerade as "no results". Credentials, model choice and transport come
from ``neo.core.intelligence`` — the single engine every direct API call uses.
"""
from __future__ import annotations

import re
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent.parent
# the web app runs with the repo root as cwd, but a test or a script may not — and
# ``neo`` has to resolve from the repo root.
if str(REPO) not in sys.path:
    sys.path.insert(0, str(REPO))

from neo.core import intelligence  # noqa: E402

# How many BM25 hits to pull, and the ceiling on candidates handed to the
# model. 400 x ~160 chars is roughly 18k input tokens — a few cents per
# search on the fast tier, and well inside the context window.
_FTS_LIMIT = 150
_MAX_CANDIDATES = 400

# Ceiling on how many task numbers the ranker may RETURN. Latency of the rank
# call is driven by its OUTPUT, not the ~24k-token input: the model_spend
# ledger for purpose=task_search shows ~1s for a ~30-token
# answer and 4-6s for every answer that ran into max_tokens=1024 — the
# prompt said "be inclusive" over up to 400 candidates, so a broad query had
# the model list hundreds of numbers. Those were the 5.8-6.9s
# /api/tasks/search spikes, AND they were wrong: a max_tokens
# stop makes complete_json return None, so the user silently got the
# substring fallback instead of the ranking. 50 numbers is ~200 output
# tokens — well inside max_tokens — and more rows than the list shows at once.
# Do NOT express this as maxItems in _RANK_SCHEMA: structured outputs reject
# array-length constraints, which would turn every search into the fallback.
_MAX_RESULTS = 50

# The rank answer's token budget. 50 numbers is ~200 tokens; 512 leaves room
# for the JSON wrapper and still HALVES the worst case. The ledger,
# after the 50-cap shipped, still showed two answers running into
# the old 1024 cap at 5.0s and 6.5s, each degrading to the substring
# fallback; a runaway now stops at roughly half that.
_RANK_MAX_TOKENS = 512


# The reply shape, enforced SERVER-SIDE by output_config.format. Before this
# (cr-roadmap-36f900ec item 2B) the model was asked for "ONLY a JSON array"
# and the answer was recovered with a regex over its prose — and when the
# regex missed, _rank returned [], which reads to the user as "Neo has no
# prior work on this". A wrong answer, produced silently, from a response
# that was probably correct. A schema cannot miss.
_RANK_SCHEMA = {
    "type": "object",
    "properties": {
        "task_numbers": {
            "type": "array",
            "items": {"type": "integer"},
            "description": "Matching task numbers, most relevant first.",
        },
    },
    "required": ["task_numbers"],
    "additionalProperties": False,
}


def _rank(query: str, items: list[tuple[int, str]], *,
          requester: str | None = None, store=None) -> list[int] | None:
    """Ask the fast model which task numbers match, ranked.

    ``None`` means the API was unavailable and the caller should fall back.
    ``[]`` now means what it says — the model found nothing — because the
    shape is guaranteed and can no longer fail to parse.
    """
    if not items:
        return None
    listing = "\n".join(f"{n}: {t[:160]}" for n, t in items)
    prompt = (
        f'Search query: "{query}"\n\n'
        f"Tasks (number: text):\n{listing}\n\n"
        "Return the task numbers that semantically match the query — by "
        "topic, org/client, person, or intent — most relevant first. Be "
        "inclusive of plausible matches, exclude clearly-unrelated ones. "
        f"Return at most {_MAX_RESULTS} task numbers: the best "
        f"{_MAX_RESULTS} if more match."
    )
    data = intelligence.complete_json(
        prompt, purpose="task_search", max_tokens=_RANK_MAX_TOKENS,
        schema=_RANK_SCHEMA, timeout=20,
        # FOR the person searching their own tasks.
        requester=requester, store=store,
    )
    if not isinstance(data, dict):
        return None
    nums = data.get("task_numbers")
    if not isinstance(nums, list):
        return None
    out: list[int] = []
    for x in nums:
        try:
            out.append(int(x))
        except (TypeError, ValueError):
            continue
    # The prompt asks for at most _MAX_RESULTS; the slice makes it a promise.
    return out[:_MAX_RESULTS]


def _candidates(store, query: str, limit: int) -> tuple[list[tuple[int, str]], int]:
    """The candidate set handed to the ranker, best-first, and how many of
    them came from RETRIEVAL (FTS + keyword pool) rather than the recency
    tail. Shared by :func:`search` and :func:`retrieve` so the fast preview
    and the ranked answer can never disagree about scope: both read only
    through the caller's (owner-scoped) store."""
    items: list[tuple[int, str]] = []
    seen: set[int] = set()

    # Title FIRST in the candidate text, then the full-text match snippet.
    # Each candidate is truncated to 160 chars for the prompt, and these are
    # the two fields that actually carry the topic: user_message is often a
    # throwaway opener ("New conversation") and the summary drifts to the
    # latest sub-topic (a thread titled "Office Supplies" but summarized as a
    # store signup probe is unfindable by "Supplies" unless the title rides
    # in). The snippet is the matching excerpt from whichever
    # thread MESSAGE matched — without it, a thread retrieved by mid-thread
    # text would be correctly rejected by a ranker shown only its header.
    def _add(n, title, um, sm, snip=None) -> None:
        if n is None or n in seen:
            return
        seen.add(n)
        items.append(
            (n, f"{title or ''} {snip or ''} {um or ''} {sm or ''}".strip()))

    # 1) FTS5 BM25 retrieval FIRST — relevance-ranked across ALL history.
    #    This is the retrieval step the ranker never had (item 2C): the LIKE
    #    pool below selects on "matches any token" and then orders by
    #    last_active_at, so on a 1,483-task corpus the 200-row window fills
    #    with whatever is NEWEST among loose matches and a genuinely-matching
    #    older thread is evicted before the model can see it. Reranking cannot
    #    recover a row that was never a candidate.
    #
    #    It is a UNION, not a replacement: FTS can only ADD candidates here,
    #    so a box whose SQLite lacks FTS5 (or an index still backfilling)
    #    keeps exactly the previous behaviour.
    fts = getattr(store, "search_tasks_fts", None)
    if callable(fts):
        try:
            # all_owners=True: scope is the caller's, as for the pool below
            # (every route hands this a ScopedStore, which ignores the flag).
            for r in fts(query, limit=_FTS_LIMIT, all_owners=True):
                _add(r.get("task_number"), r.get("ai_title"),
                     r.get("user_message"), r.get("summary"),
                     r.get("match_snippet"))
        except Exception:  # noqa: BLE001 — retrieval is additive, never fatal
            pass

    # 2) Keyword matches across ALL history. Recency alone is wrong here:
    #    the daily meeting-prep auto-tasks flood the recent window and evict old
    #    topical threads ("Acme project plan") from the candidate set, so a
    #    recent-only pool can't find them. search_tasks_by_topic spans full
    #    history by user_message/summary keyword (owner-scoped). We pull a WIDE
    #    pool then rank by how many DISTINCT query terms a task matches, so a
    #    task sharing "Acme project plan" beats one that merely shares "plan".
    toks = {t for t in re.split(r"\W+", query.lower()) if len(t) >= 3}
    try:
        # all_owners=True is the EXPLICIT cross-user flag the base Store now
        # requires: scope here is the caller's — every
        # route hands us a ScopedStore, which ignores the flag and stays bound
        # to its one owner. Without it an unscoped single-tenant Store would
        # raise and silently degrade search to recency-only.
        pool = store.search_tasks_by_topic(query, limit=200, all_owners=True)
    except Exception:  # noqa: BLE001 — fall back to recency-only below
        pool = []

    def _score(r) -> int:
        blob = (f"{r.get('ai_title') or ''} {r.get('match_snippet') or ''} "
                f"{r.get('user_message') or ''} {r.get('summary') or ''}"
                ).lower()
        return sum(1 for t in toks if t in blob)

    for r in sorted(pool, key=lambda r: (-_score(r), -(r.get("last_active_at") or 0))):
        _add(r.get("task_number"), r.get("ai_title"),
             r.get("user_message"), r.get("summary"))
    n_retrieved = len(items)
    # 3) Then recent tasks for freshness / topic-less queries.
    if limit > 0:
        for r in store.list_recent_tasks(limit=limit):
            _add(r.get("task_number"), r.get("ai_title"),
                 r.get("user_message"), r.get("summary"))

    # Bound what the prompt costs. Items are already in descending usefulness
    # (best BM25 match -> token-scored keyword hit -> merely recent), so the
    # cut falls on the recency tail, which is the cheapest thing to lose.
    if len(items) > _MAX_CANDIDATES:
        items = items[:_MAX_CANDIDATES]
    return items, min(n_retrieved, len(items))


def retrieve(store, query: str) -> list[int]:
    """The FAST preview: retrieval hits (FTS BM25, then token-scored keyword
    matches) in retrieval order, capped at _MAX_RESULTS — no model call.

    WHY (round 2): the Haiku rerank is ~1-1.8s even for a short
    answer (it reads ~24k input tokens every time) and 4-6s when an answer
    runs long, so the list sat empty for 1.5-6s on every search. The SPA asks
    for this first (SQLite time), shows it, and swaps in the ranked answer
    from :func:`search` when it lands. The FINAL list is still the ranked
    one; this only fills the wait. Same scoped store, same candidates, so it
    can never show a task the ranked answer could not."""
    query = (query or "").strip()
    if not query:
        return []
    items, n_retrieved = _candidates(store, query, limit=0)
    return [n for n, _ in items[:n_retrieved]][:_MAX_RESULTS]


def search(store, query: str, *, limit: int = _MAX_CANDIDATES,
           requester: str | None = None, info: dict | None = None) -> list[int]:
    """Return task_numbers matching ``query`` semantically, most relevant first.
    Scope is the caller's responsibility (pass an owner-scoped store).

    ``limit`` sizes ONLY the stage-3 recency pool (the fallback for a
    zero-keyword-overlap query like "who owes me follow-ups"). It used to
    default to 60: a real-but-older match that shared no tokens with the
    query never reached the ranker, which returned a well-formed, honestly
    wrong [] over a candidate set missing the one answer. Defaulting it to
    the same ceiling as _MAX_CANDIDATES means recency can fill the whole
    candidate budget when the other two stages find nothing.

    ``info``, when given, gets ``ranked``: True when the model answered,
    False when this is the substring fallback (the route caches only the
    former — a degraded answer must not stick for a whole TTL)."""
    query = (query or "").strip()
    if info is not None:
        info["ranked"] = False
    if not query:
        return []
    items, _ = _candidates(store, query, limit)

    # Test stand-ins take (query, items); the searcher rides along when known
    # (with none, the router refuses and the keyword fallback answers).
    nums = _rank(query, items,
                 **({"requester": requester, "store": store} if requester else {}))
    if nums is None:  # API unavailable → substring fallback so search still works
        ql = query.lower()
        nums = [n for n, t in items if ql in t.lower()]
    elif info is not None:
        info["ranked"] = True
    valid = {n for n, _ in items}
    return [n for n in nums if n in valid]
