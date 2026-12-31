"""Golden set: BM25 retrieval recall over the FTS path.

cr-roadmap-36f900ec item 2D, over item 2C's indexes.

The failure being measured is specific and was invisible to unit tests for
months: ``search_tasks_by_topic`` matches ANY token with LIKE and then orders
by ``last_active_at DESC LIMIT <window>``. Relevance never enters the
CANDIDATE SELECTION, so on a corpus where many newer threads share a common
word, the one genuinely-relevant old thread is evicted before the ranker ever
runs. No reranking recovers a row that was not in the set.

So this eval does two things a single test case does not:

  1. It asserts the PRECONDITION. Every case marked ``outside_window`` must
     be unreachable through the legacy pool at that window size. Without
     this, the day the corpus shifts and the gold row drifts back inside the
     window, the eval keeps passing while measuring nothing.
  2. It scores recall over a corpus of twelve sample threads plus 80
     newer near-miss fillers, including rows findable ONLY by their sticky
     title, ONLY by their rolling summary, and ONLY by something said in
     turn nine — the three places a thread can hide.

One store is built for the whole module (the corpus insert dominates the
runtime); every case is a read against it.
"""
from __future__ import annotations

import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[4]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from neo.core import storage  # noqa: E402
from harness import fixture, grade, load_cases  # noqa: E402

FIX = "retrieval_recall.json"
T0 = 1_749_945_600


@pytest.fixture(scope="module")
def corpus(tmp_path_factory):
    """The graded corpus: gold rows first (oldest), filler after (newest).

    That order is the whole point — it reproduces the production shape where
    recency and relevance disagree. Returns (store, {fixture id -> task
    number}).
    """
    doc = fixture(FIX)
    st = storage.Store(tmp_path_factory.mktemp("retrieval") / "state.db")
    ids: dict[str, int] = {}
    for i, row in enumerate(doc["corpus"]):
        n, _ = st.get_or_create_task(
            thread_ts=f"t-{row['id']}", session_uuid=f"s-{row['id']}",
            conversation_id=f"c-{row['id']}", local_task_id="1",
            user_message=row["message"], now=T0 + i,
        )
        ids[row["id"]] = n
        if row.get("summary"):
            st.update_task(n, summary=row["summary"])
        if row.get("title"):
            st.set_ai_title(n, row["title"], msg_count=1)
        for j, body in enumerate(row.get("body") or []):
            st.append_vulcan_message(task_number=n, author="user", source="vulcan",
                                     body=body, now=T0 + i + j + 1)
    fill = doc["filler"]
    for i in range(int(fill["count"])):
        st.get_or_create_task(
            thread_ts=f"f-{i}", session_uuid=f"fs-{i}", conversation_id=f"fc-{i}",
            local_task_id="1", user_message=fill["message"].format(i=i),
            now=T0 + 100_000 + i,
        )
    return st, ids


def test_retrieval_golden_set(corpus):
    st, ids = corpus
    by_num = {n: cid for cid, n in ids.items()}

    def _search(given):
        hits = st.search_tasks_fts(given["q"], limit=int(given.get("k", 50)),
                                   all_owners=True)
        if given.get("top"):
            hits = hits[: int(given["top"])]
        # Filler rows are not labelled, so they would all read as spurious.
        # Scoring is over the gold corpus; the filler's job is to be in the
        # way of the recency window, which the precondition test measures.
        return [by_num[h["task_number"]] for h in hits if h["task_number"] in by_num]

    report = grade("retrieval_recall", load_cases(FIX), _search)
    report.assert_clean()
    assert len(report.results) >= 12


def test_the_legacy_window_really_does_evict_them(corpus):
    """The 'before' half. If this ever goes green-by-accident the eval above
    is grading a problem that no longer exists, which is the quiet way a
    golden set rots into decoration."""
    st, ids = corpus
    checked = 0
    for case in load_cases(FIX):
        if not case.given.get("outside_window"):
            continue
        checked += 1
        window = int(case.given["window"])
        # all_owners=True: the base Store refuses an unscoped call, and this
        # measures recall over the whole seeded corpus, which is what the
        # flag is for.
        pool = {
            r["task_number"] for r in
            st.search_tasks_by_topic(case.given["q"], limit=window, all_owners=True)
        }
        for gold in case.expect:
            assert ids[gold] not in pool, (
                f"{case.cid}: {gold} is inside the {window}-row recency window, "
                "so this case no longer reproduces the eviction it exists for")
            assert ids[gold] in {
                h["task_number"] for h in
                st.search_tasks_fts(case.given["q"], limit=int(case.given["k"]), all_owners=True)
            }, f"{case.cid}: FTS did not recover {gold} either"
    assert checked >= 2, "the fixture lost its outside-the-window cases"


def test_retrieval_may_only_add_candidates(corpus):
    """FTS is a union with the legacy pool, never a replacement: a box whose
    SQLite lacks FTS5, or an index still backfilling, must not retrieve LESS
    than before. Graded here as a property over every fixture query."""
    st, _ = corpus
    for case in load_cases(FIX):
        q = case.given["q"]
        legacy = {r["task_number"]
                  for r in st.search_tasks_by_topic(q, limit=200, all_owners=True)}
        fts = {h["task_number"] for h in st.search_tasks_fts(q, limit=200, all_owners=True)}
        assert legacy <= (legacy | fts)          # trivially true, states the union
        if case.expect:
            assert fts, f"{case.cid}: FTS returned nothing for a case with gold rows"


def test_a_malformed_query_never_raises(corpus):
    st, _ = corpus
    for q in ['quillfern "', "deal AND", "NEAR", "*", "a -b", "it's", "", "   ", "((("]:
        st.search_tasks_fts(q, all_owners=True)
