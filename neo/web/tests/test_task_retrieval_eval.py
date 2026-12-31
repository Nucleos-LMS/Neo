"""Fixture-driven evals for the task-search model layer.

cr-roadmap-36f900ec items 2B (structured outputs), 2C (real retrieval) and
2D (an eval harness). Before this, every AI behaviour in Neo shipped
unmeasured: there was no eval harness for it, and root ``evals/`` held only
voice-path scripts.

These are the DETERMINISTIC evals — retrieval recall, output parsing, tenant
scoping — so they live as pytest cases rather than a standalone harness
nobody runs. The promotion gate already runs this suite on every candidate,
which is the whole point of measuring: a regression here REFUSES a ship.

No network and no model: the API is stubbed, and what is being graded is
Neo's own code around it.
"""
from __future__ import annotations

import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(ROOT))

from neo.core import intelligence  # noqa: E402
from neo.core import storage  # noqa: E402
from neo.web import task_search  # noqa: E402

ALEX = "alex@example.com"
MEMBER_A = "member_a@example.com"
T0 = 1_749_945_600


def _seed(st, *, owner=None, bulk=250):
    """A corpus shaped like the real failure: one old, genuinely-relevant
    thread buried under newer ones that share a common word.

    ``bulk`` must exceed the 200-row LIKE window for the eviction eval; the
    other cases pass a small number because inserts dominate their runtime.
    """
    target, _ = st.get_or_create_task(
        thread_ts="t-quillfern", session_uuid="s-quillfern", conversation_id="c-quillfern",
        local_task_id="1", user_message="Quillfern pricing for the Acme site",
        now=T0, owner_email=owner,
    )
    for i in range(bulk):
        st.get_or_create_task(
            thread_ts=f"t-{i}", session_uuid=f"s-{i}", conversation_id=f"c-{i}",
            local_task_id="1", user_message=f"Deal review number {i}",
            now=T0 + 1000 + i, owner_email=owner,
        )
    return target


# --------------------------------------------------------------------------
# 2C — retrieval recall
# --------------------------------------------------------------------------

def test_the_only_match_outside_the_candidate_window_is_found(tmp_path):
    """The eval the item exists for.

    ``search_tasks_by_topic`` matches ANY token with LIKE and then orders by
    ``last_active_at DESC LIMIT 200``. The Quillfern thread is the oldest row and
    250 newer rows contain "deal", so it is evicted from the candidate set
    before any reranking happens — no model can recover a row it never saw.
    BM25 ranks on relevance instead, and "quillfern" is a rare term.
    """
    st = storage.Store(tmp_path / "state.db")
    target = _seed(st)

    # all_owners=True because the base Store now REFUSES an unscoped call
    #. This eval measures recall over the whole
    # seeded corpus, which is exactly what that flag is for.
    legacy = {
        r["task_number"]
        for r in st.search_tasks_by_topic("quillfern deal", limit=200, all_owners=True)
    }
    assert target not in legacy, "precondition: the old pool should miss it"

    fts = {r["task_number"] for r in st.search_tasks_fts("quillfern deal", limit=150, all_owners=True)}
    assert target in fts


def test_retrieval_ranks_the_rare_term_first(tmp_path):
    st = storage.Store(tmp_path / "state.db")
    target = _seed(st, bulk=20)
    hits = st.search_tasks_fts("quillfern deal", limit=10, all_owners=True)
    assert hits and hits[0]["task_number"] == target


def test_retrieval_is_a_union_never_a_loss(tmp_path, monkeypatch):
    """FTS may only ADD candidates: a box whose SQLite lacks FTS5, or an
    index still backfilling, must keep exactly the previous behaviour."""
    st = storage.Store(tmp_path / "state.db")
    _seed(st, bulk=5)
    seen: list[set] = []

    def _rank(q, items):
        seen.append({n for n, _ in items})
        return []
    monkeypatch.setattr(task_search, "_rank", _rank)

    task_search.search(st, "quillfern deal review")          # FTS available
    monkeypatch.setattr(storage.Store, "search_tasks_fts",
                        lambda self, q, **kw: [], raising=True)
    task_search.search(st, "quillfern deal review")          # FTS unavailable

    with_fts, without_fts = seen
    assert without_fts, "the legacy pool must still produce candidates"
    assert without_fts <= with_fts, "FTS removed candidates instead of adding"


def test_index_tracks_edits_and_deletes(tmp_path):
    """The index is external-content with triggers; a renamed or deleted task
    must not keep answering searches for its old text."""
    st = storage.Store(tmp_path / "state.db")
    n, _ = st.get_or_create_task(
        thread_ts="t1", session_uuid="s1", conversation_id="c1", local_task_id="1",
        user_message="Tamarind logistics", now=T0)
    assert [r["task_number"] for r in st.search_tasks_fts("tamarind", all_owners=True)] == [n]

    st.update_task(n, user_message="Antananarivo logistics")
    assert st.search_tasks_fts("tamarind", all_owners=True) == []
    assert [r["task_number"] for r in st.search_tasks_fts("antananarivo", all_owners=True)] == [n]


def test_title_is_searchable_when_message_and_summary_are_not(tmp_path):
    """A thread can be titled "New Projector At Acme Store" while its
    user_message is the literal "New conversation" and its summary has drifted
    to a signup sub-topic. If search indexes only user_message + summary, a
    search for "Projector" cannot find the one thread entirely about it. The
    sticky title is often the ONLY on-topic field — it must be retrievable
    and visible to the ranker."""
    st = storage.Store(tmp_path / "state.db")
    n, _ = st.get_or_create_task(
        thread_ts="t1", session_uuid="s1", conversation_id="c1", local_task_id="1",
        user_message="New conversation", now=T0)
    st.update_task(n, summary="Vendor signup still pending at the last check")
    st.set_ai_title(n, "New Projector At Acme Store", msg_count=1)

    # Retrieval: both the FTS index and the LIKE pool must match on title.
    assert [r["task_number"] for r in st.search_tasks_fts("projector", all_owners=True)] == [n]
    assert n in {
        r["task_number"]
        for r in st.search_tasks_by_topic("projector", limit=50, all_owners=True)
    }

    # Ranking: the model must SEE the title in the candidate text — a
    # candidate reading "New conversation Vendor signup…" would be excluded
    # by a correct model, which is how the thread stayed invisible even
    # while sitting in the recency pool.
    scoped = st.for_owner("alex@example.com")
    assert [r["task_number"] for r in scoped.search_tasks_fts("projector")] == [n]
    captured: list[list[tuple[int, str]]] = []

    def _rank(q, items):
        captured.append(items)
        return [num for num, t in items if "projector" in t.lower()]
    orig = task_search._rank
    task_search._rank = _rank
    try:
        assert task_search.search(st, "Projector") == [n]
    finally:
        task_search._rank = orig
    text = dict(captured[0])[n]
    assert "projector" in text.lower()
    assert text.lower().startswith("new projector"), "title must lead the 160-char cut"


def test_legacy_two_column_fts_index_migrates_in_place(tmp_path):
    """A box that built the index before ai_title joined it has a 2-column
    tasks_fts plus 2-column triggers baked into its schema. The ensure step
    must detect that shape, rebuild with the title column, and re-point the
    triggers — silently keeping the old index would keep titles unsearchable
    on exactly the long-lived production DBs that matter."""
    st = storage.Store(tmp_path / "state.db")
    n, _ = st.get_or_create_task(
        thread_ts="t1", session_uuid="s1", conversation_id="c1", local_task_id="1",
        user_message="New conversation", now=T0)
    with st._conn() as c:
        for trg in ("tasks_fts_ai", "tasks_fts_ad", "tasks_fts_au"):
            c.execute(f"DROP TRIGGER IF EXISTS {trg}")
        c.execute("DROP TABLE IF EXISTS tasks_fts")
        c.execute(
            "CREATE VIRTUAL TABLE tasks_fts USING fts5("
            "  user_message, summary, content='tasks', content_rowid='task_number')")
        # The old-shape triggers too: a real pre-migration DB carries them in
        # its schema, and left in place they would feed 2-column rows into the
        # rebuilt 3-column index.
        c.execute(
            "CREATE TRIGGER tasks_fts_ai AFTER INSERT ON tasks BEGIN"
            "  INSERT INTO tasks_fts(rowid, user_message, summary)"
            "  VALUES (new.task_number, new.user_message, new.summary); END")
        c.execute(
            "CREATE TRIGGER tasks_fts_ad AFTER DELETE ON tasks BEGIN"
            "  INSERT INTO tasks_fts(tasks_fts, rowid, user_message, summary)"
            "  VALUES ('delete', old.task_number, old.user_message, old.summary);"
            " END")
        c.execute(
            "CREATE TRIGGER tasks_fts_au"
            " AFTER UPDATE OF user_message, summary ON tasks BEGIN"
            "  INSERT INTO tasks_fts(tasks_fts, rowid, user_message, summary)"
            "  VALUES ('delete', old.task_number, old.user_message, old.summary);"
            "  INSERT INTO tasks_fts(rowid, user_message, summary)"
            "  VALUES (new.task_number, new.user_message, new.summary); END")
        c.execute("INSERT INTO tasks_fts(tasks_fts) VALUES('rebuild')")

    st.set_ai_title(n, "New Projector At Acme Store", msg_count=1)
    assert [r["task_number"] for r in st.search_tasks_fts("projector", all_owners=True)] == [n]
    # And the rebuilt triggers track later title edits.
    st.set_ai_title(n, "Spring Office Move", msg_count=3)
    assert st.search_tasks_fts("projector", all_owners=True) == []
    assert [r["task_number"] for r in st.search_tasks_fts("spring office", all_owners=True)] == [n]


def test_full_thread_text_is_searchable(tmp_path):
    """FULL THREAD TEXT: search covers the whole thread, not just its
    header. A topic raised mid-conversation lives only
    in vulcan_thread_messages — header fields (title, first message, summary)
    never mention it — and must still be findable. This also exercises the
    msgs_fts BACKFILL: the messages are appended before the first search, so
    on a pre-upgrade corpus the index is built from existing rows."""
    st = storage.Store(tmp_path / "state.db")
    n, _ = st.get_or_create_task(
        thread_ts="t1", session_uuid="s1", conversation_id="c1", local_task_id="1",
        user_message="New conversation", now=T0)
    st.update_task(n, summary="Vendor signup still pending at the last check")
    st.set_ai_title(n, "Errands", msg_count=1)
    st.append_vulcan_message(
        task_number=n, author="user", source="vulcan",
        body="also can you price out projector rental at Acme Store",
        now=T0 + 10)

    hits = st.search_tasks_fts("projector", all_owners=True)
    assert [r["task_number"] for r in hits] == [n]
    # The matching excerpt rides along so the ranker can see WHY it matched.
    assert "projector" in (hits[0].get("match_snippet") or "").lower()

    scoped = st.for_owner(ALEX)
    s_hits = scoped.search_tasks_fts("projector")
    assert [r["task_number"] for r in s_hits] == [n]
    assert "projector" in (s_hits[0].get("match_snippet") or "").lower()

    # Ranking: a retrieved-by-body thread whose header never says "projector"
    # would be correctly excluded by a ranker shown only the header — the
    # snippet must reach the candidate text.
    captured: list[list[tuple[int, str]]] = []

    def _rank(q, items):
        captured.append(items)
        return [num for num, t in items if "projector" in t.lower()]
    orig = task_search._rank
    task_search._rank = _rank
    try:
        assert task_search.search(st, "Projector") == [n]
    finally:
        task_search._rank = orig
    assert "projector" in dict(captured[0])[n].lower()


def test_message_index_tracks_appends_edits_and_deletes(tmp_path):
    """After the backfill, the TRIGGERS keep msgs_fts true: new turns are
    searchable without a rebuild, and a rewritten body (the live-progress
    note pattern) stops answering for its old text."""
    st = storage.Store(tmp_path / "state.db")
    n, _ = st.get_or_create_task(
        thread_ts="t1", session_uuid="s1", conversation_id="c1", local_task_id="1",
        user_message="New conversation", now=T0)
    assert st.search_tasks_fts("tamarind", all_owners=True) == []     # index now exists, empty

    mid = st.append_vulcan_message(
        task_number=n, author="echo", source="vulcan",
        body="booked the Tamarind leg", now=T0 + 10)
    assert [r["task_number"] for r in st.search_tasks_fts("tamarind", all_owners=True)] == [n]

    st.update_vulcan_message_body(mid, "booked the Antananarivo leg")
    assert st.search_tasks_fts("tamarind", all_owners=True) == []
    assert [r["task_number"] for r in st.search_tasks_fts("antananarivo", all_owners=True)] == [n]


def test_message_text_is_owner_scoped(tmp_path):
    """Message bodies are the deepest text in the store — a tenant must not
    be able to fish another user's thread up by what was SAID in it."""
    st = storage.Store(tmp_path / "state.db")
    st.add_invited_user(email=ALEX, role="owner", allow_external_elevated=True)
    st.add_invited_user(email=MEMBER_A, role="member")
    theirs, _ = st.get_or_create_task(
        thread_ts="t-n", session_uuid="s-n", conversation_id="c-n", local_task_id="1",
        user_message="Alex planning thread", now=T0, owner_email=ALEX)
    st.append_vulcan_message(
        task_number=theirs, author="user", source="vulcan",
        body="the Zanzibar itinerary and budget", now=T0 + 5)

    assert st.for_owner(MEMBER_A).search_tasks_fts("zanzibar") == []
    assert [r["task_number"]
            for r in st.for_owner(ALEX).search_tasks_fts("zanzibar")] == [theirs]


def test_a_malformed_query_cannot_break_search(tmp_path):
    """Raw user text reaches the FTS5 parser, where a stray quote or a bare
    NEAR/AND/OR is a syntax error rather than a search."""
    st = storage.Store(tmp_path / "state.db")
    _seed(st, bulk=5)
    for q in ['quillfern "', 'deal AND', 'NEAR', '*', 'a -b', "it's", ""]:
        st.search_tasks_fts(q, all_owners=True)          # must not raise
    assert st.search_tasks_fts('"quillfern"', all_owners=True)


def test_retrieval_is_owner_scoped(tmp_path):
    """A full-text index is exactly where a cross-tenant leak would hide:
    the ranking makes another user's task look like the best answer."""
    st = storage.Store(tmp_path / "state.db")
    st.add_invited_user(email=ALEX, role="owner", allow_external_elevated=True)
    st.add_invited_user(email=MEMBER_A, role="member")
    mine, _ = st.get_or_create_task(
        thread_ts="t-a", session_uuid="s-a", conversation_id="c-a", local_task_id="1",
        user_message="Member_a private Tamarind deal", now=T0, owner_email=MEMBER_A)
    theirs, _ = st.get_or_create_task(
        thread_ts="t-n", session_uuid="s-n", conversation_id="c-n", local_task_id="1",
        user_message="Alex private Tamarind deal", now=T0, owner_email=ALEX)

    seen = {r["task_number"] for r in st.for_owner(MEMBER_A).search_tasks_fts("tamarind")}
    assert seen == {mine}
    assert theirs not in seen


# --------------------------------------------------------------------------
# 2B — structured outputs
# --------------------------------------------------------------------------

class _Blk:
    def __init__(self, text): self.type, self.text = "text", text


class _Resp:
    def __init__(self, text, stop_reason="end_turn"):
        self.content, self.stop_reason = [_Blk(text)], stop_reason


class _FakeClient:
    """Minimal stand-in for anthropic.Anthropic."""
    def __init__(self, reply): self._reply, self.kwargs = reply, None
    @property
    def messages(self): return self
    def create(self, **kw):
        self.kwargs = kw
        if isinstance(self._reply, Exception):
            raise self._reply
        return self._reply


@pytest.fixture()
def fake_api(monkeypatch):
    def _install(reply):
        c = _FakeClient(reply)
        monkeypatch.setattr(intelligence, "_cached", lambda kind, timeout, requester=None, **kw: (c, intelligence.decision(requester, **kw)))
        return c
    return _install


def test_the_schema_is_actually_sent(fake_api):
    c = fake_api(_Resp('{"task_numbers":[7]}'))
    out = intelligence.complete_json(
        "q", purpose="task_search", max_tokens=100,
        schema={"type": "object", "properties": {}, "additionalProperties": False})
    assert out == {"task_numbers": [7]}
    fmt = c.kwargs["output_config"]["format"]
    assert fmt["type"] == "json_schema" and "schema" in fmt


def test_prose_is_a_failure_not_an_empty_result(fake_api):
    """THE BUG THIS ITEM EXISTS FOR.

    The old ranker regexed a JSON array out of the model's prose and returned
    ``[]`` when the regex missed — so a correct answer in an unexpected
    wrapper became "Neo has no prior work on this". Unparseable must mean
    "fall back", never "nothing matched".
    """
    fake_api(_Resp("The matching tasks are 101 and 102."))
    assert intelligence.complete_json(
        "q", purpose="task_search", max_tokens=100, schema={"type": "object"}) is None


@pytest.mark.parametrize("stop", ["refusal", "max_tokens"])
def test_truncated_or_declined_output_is_a_failure(fake_api, stop):
    """Half an object that happens to parse is still not an answer."""
    fake_api(_Resp('{"task_numbers":[1]}', stop_reason=stop))
    assert intelligence.complete_json(
        "q", purpose="task_search", max_tokens=100, schema={"type": "object"}) is None


def test_api_error_is_a_failure(fake_api):
    fake_api(RuntimeError("503"))
    assert intelligence.complete_json(
        "q", purpose="task_search", max_tokens=100, schema={"type": "object"}) is None


def test_no_key_is_a_failure(monkeypatch):
    monkeypatch.setattr(intelligence, "_cached", lambda kind, timeout, requester=None, **kw: (None, intelligence.decision(requester, **kw)))
    assert intelligence.complete_json(
        "q", purpose="task_search", max_tokens=100, schema={"type": "object"}) is None


# --------------------------------------------------------------------------
# 2B — what the ranker does with each outcome
# --------------------------------------------------------------------------

def test_substring_fallback_still_fires_when_the_api_is_absent(tmp_path, monkeypatch):
    """Search must keep working with no API key at all."""
    st = storage.Store(tmp_path / "state.db")
    target = _seed(st, bulk=5)
    monkeypatch.setattr(task_search.intelligence, "_cached", lambda kind, timeout, requester=None, **kw: (None, task_search.intelligence.decision(requester, **kw)))
    monkeypatch.setattr(task_search.intelligence, "complete_json",
                        lambda *a, **kw: None)
    assert target in task_search.search(st, "Quillfern pricing")


def test_an_empty_model_answer_is_now_trusted(tmp_path, monkeypatch):
    """With the shape guaranteed, ``[]`` means the model found nothing — so
    it is an answer, not a parse failure to paper over with substrings."""
    st = storage.Store(tmp_path / "state.db")
    _seed(st, bulk=5)
    monkeypatch.setattr(task_search.intelligence, "complete_json",
                        lambda *a, **kw: {"task_numbers": []})
    assert task_search.search(st, "Quillfern pricing") == []


def test_ranked_numbers_are_filtered_to_real_candidates(tmp_path, monkeypatch):
    """A hallucinated task number must never reach the caller."""
    st = storage.Store(tmp_path / "state.db")
    target = _seed(st, bulk=5)
    monkeypatch.setattr(task_search.intelligence, "complete_json",
                        lambda *a, **kw: {"task_numbers": [target, 999999]})
    assert task_search.search(st, "Quillfern pricing") == [target]


def test_candidate_count_is_bounded(tmp_path, monkeypatch):
    """The prompt is paid for per search; the pool must not grow without a
    ceiling now that retrieval adds a third source."""
    st = storage.Store(tmp_path / "state.db")
    _seed(st, bulk=40)
    captured = {}

    def _rank(q, items):
        captured["n"] = len(items)
        return []
    monkeypatch.setattr(task_search, "_rank", _rank)
    # Lower the ceiling rather than seed past the real one: what is being
    # graded is that the cut happens, not the specific number.
    monkeypatch.setattr(task_search, "_MAX_CANDIDATES", 10)
    task_search.search(st, "deal review")
    assert captured["n"] == 10


# --------------------------------------------------------------------------
# Rank-call latency: the answer must be bounded
# --------------------------------------------------------------------------

def _capture_rank_call(monkeypatch, answer):
    seen = {}

    def _fake(prompt, **kw):
        seen["prompt"] = prompt
        seen.update(kw)
        return answer
    monkeypatch.setattr(task_search.intelligence, "complete_json", _fake)
    return seen


def test_ranker_is_asked_for_a_bounded_answer_that_fits_max_tokens(monkeypatch):
    """The 5.8-6.9s /api/tasks/search spikes were rank answers that ran into
    max_tokens=1024 (hundreds of numbers for a broad query). The prompt must
    cap the answer, and the cap must fit the token budget with room to spare
    (~4 tokens per number in a JSON array; 8 leaves headroom)."""
    items = [(n, f"deal review {n}") for n in range(1, 401)]
    seen = _capture_rank_call(monkeypatch, {"task_numbers": [1]})
    task_search._rank("deal", items)
    cap = task_search._MAX_RESULTS
    assert cap <= 60, "a large cap brings the long, truncating answers back"
    assert f"at most {cap}" in seen["prompt"]
    assert cap * 8 <= seen["max_tokens"]


def test_an_over_long_rank_answer_is_cut_to_the_cap(monkeypatch):
    items = [(n, f"deal review {n}") for n in range(1, 401)]
    _capture_rank_call(monkeypatch, {"task_numbers": list(range(1, 301))})
    out = task_search._rank("deal", items)
    assert out == list(range(1, task_search._MAX_RESULTS + 1))


def test_the_cap_is_not_a_schema_constraint():
    """Structured outputs reject array-length keywords; putting the cap in the
    schema would fail every rank call and silently degrade every search to
    the substring fallback."""
    import json
    blob = json.dumps(task_search._RANK_SCHEMA)
    assert "maxItems" not in blob and "minItems" not in blob
