"""Integration tests for the shared thread-context builder.

This is the ONE builder every chat surface (Slack/Teams/web) routes through so
the same question yields the same memory — and therefore the same answer —
regardless of where it was asked. These pin the behaviors that matter:

  * short threads inject verbatim (no summary needed);
  * long threads preserve the OPENING turn even with no summary (the
    truncation bug: the original ask must never fall out of the window);
  * a provided rolling summary replaces the older turns while the recent turns
    stay verbatim;
  * rolling_summary caches and only regenerates every N new older turns;
  * summarization failure degrades open (never raises, never breaks a turn).
"""
import sys
from pathlib import Path


from neo.core import thread_context as tc  # noqa: E402


def _msgs(n, start=0):
    return [
        tc.normalize("alex" if i % 2 == 0 else "echo", f"msg{start + i}")
        for i in range(n)
    ]


# ---- normalize ----------------------------------------------------------

def test_normalize_maps_author_and_drops_empty():
    assert tc.normalize("alex", "hi") == {"author": "Alex", "text": "hi"}
    assert tc.normalize("assistant", " ok ") == {"author": "Echo", "text": "ok"}
    assert tc.normalize("echobot", "x") == {"author": "Echo", "text": "x"}
    assert tc.normalize("alex", "   ") is None
    assert tc.normalize("alex", None) is None


def test_normalize_keeps_the_real_human_who_wrote_it():
    """In a thread shared by several people each author must survive, so one
    person's work is never reported as another's."""
    assert tc.normalize(
        "finley.example@example.com", "I have retriggered it",
        display="Finley Example",
    ) == {"author": "Finley Example", "text": "I have retriggered it"}
    # No display resolved -> the raw author passes through. An email is
    # honest; naming the wrong person is not.
    assert tc.normalize("blair@example.com", "ping")["author"] == (
        "blair@example.com")
    assert tc.normalize("Finley Example", "ping")["author"] == "Finley Example"


def test_normalize_still_reads_echo_rows_as_echo():
    """A display name must never be able to turn Neo's own row into a human."""
    for a in tc.ECHO_AUTHOR_IDS:
        assert tc.normalize(a, "x", display="Finley Example")["author"] == "Echo"
    # 'vulcan' is the web surface's system author — non-human everywhere else
    # in the repo, so it must not start rendering as a participant now that
    # non-Neo authors pass through under their own name.
    assert tc.normalize("vulcan", "status: running")["author"] == "Echo"


def test_normalize_unknown_legacy_author_is_still_owner():
    """Single-user back-compat: rows that predate real authors are Alex's."""
    assert tc.normalize("", "hi")["author"] == "Alex"
    assert tc.normalize(None, "hi")["author"] == "Alex"
    assert tc.normalize("ALEX", "hi")["author"] == "Alex"
    assert tc.normalize("someone", "hi", display="  ")["author"] == "someone"


# ---- build_thread_context ----------------------------------------------

def test_empty_history_returns_latest():
    assert tc.build_thread_context([], "do X", surface="web") == "do X"


def test_short_thread_injects_verbatim():
    msgs = [tc.normalize("alex", "keep the themes"), tc.normalize("echo", "ok")]
    out = tc.build_thread_context(msgs, "now do X", surface="slack")
    assert "keep the themes" in out
    assert "now do X" in out
    assert "Latest message" in out
    # short thread → no summary framing
    assert "Summary of EARLIER" not in out


def test_long_thread_without_summary_preserves_opening():
    # The regression guard: the original ask must survive truncation.
    msgs = [tc.normalize("alex", "ORIGINAL SPEC keep the themes")] + _msgs(40, start=1)
    out = tc.build_thread_context(msgs, "latest ask", surface="web", recent_n=16)
    assert "ORIGINAL SPEC keep the themes" in out   # opening preserved
    assert "Original request:" in out
    assert "omitted" in out                          # honest truncation marker
    assert "latest ask" in out
    # the most-recent turns are present verbatim, the deep middle is not
    assert "msg40" in out
    assert "msg5" not in out


def test_long_thread_with_summary_uses_it():
    msgs = [tc.normalize("alex", "ORIGINAL SPEC")] + _msgs(40, start=1)
    out = tc.build_thread_context(
        msgs, "latest ask", surface="teams", recent_n=16,
        older_summary="INVARIANT: must keep the themes",
    )
    assert "INVARIANT: must keep the themes" in out
    assert "Summary of EARLIER turns" in out
    assert "msg40" in out            # recent verbatim
    assert "latest ask" in out


def test_surface_param_does_not_change_content():
    # Same messages + same latest → identical context across surfaces (the whole
    # point of unification). surface is accepted but must not alter the memory.
    msgs = _msgs(5)
    a = tc.build_thread_context(msgs, "q", surface="slack")
    b = tc.build_thread_context(msgs, "q", surface="web")
    assert a == b


# summarize_older is billed to the turn's requester (no silent system job).
WHO = "alex@example.com"


# ---- rolling_summary (cache behavior) ----------------------------------

class _FakeStore:
    def __init__(self):
        self.rows = {}
        self.set_calls = 0

    def get_thread_summary(self, key):
        return self.rows.get(str(key))

    def set_thread_summary(self, key, summary, upto_count, now):
        self.set_calls += 1
        self.rows[str(key)] = {"summary": summary, "upto_count": upto_count}


def test_rolling_summary_short_thread_returns_empty():
    store = _FakeStore()
    out = tc.rolling_summary(store, "web:1", _msgs(5), recent_n=16)
    assert out == ""
    assert store.set_calls == 0  # nothing to summarize, nothing cached


def test_rolling_summary_generates_and_caches(monkeypatch):
    monkeypatch.setattr(tc, "summarize_older", lambda older, **k: "SUMMARY v1")
    store = _FakeStore()
    out = tc.rolling_summary(store, "web:1", _msgs(40), recent_n=16)
    assert out == "SUMMARY v1"
    assert store.set_calls == 1  # generated + cached


def test_rolling_summary_uses_cache_until_stale(monkeypatch):
    calls = {"n": 0}

    def _fake(older, **k):
        calls["n"] += 1
        return f"SUMMARY {calls['n']}"

    monkeypatch.setattr(tc, "summarize_older", _fake)
    store = _FakeStore()

    # First build at 40 msgs (older=24) → generates.
    tc.rolling_summary(store, "web:1", _msgs(40), recent_n=16, refresh_every=8)
    assert calls["n"] == 1
    # +4 more older msgs (< refresh_every) → cache hit, no regen.
    out = tc.rolling_summary(store, "web:1", _msgs(44), recent_n=16, refresh_every=8)
    assert out.startswith("SUMMARY 1")
    # the 4 turns past the watermark are outside the recent window too, so
    # they ride along verbatim instead of vanishing (audit)
    assert "Turns since that summary" in out
    assert calls["n"] == 1
    # +8 more older msgs (>= refresh_every) → regenerate.
    out = tc.rolling_summary(store, "web:1", _msgs(52), recent_n=16, refresh_every=8)
    assert out == "SUMMARY 2"
    assert calls["n"] == 2


def test_rolling_summary_degrades_open_on_failure(monkeypatch):
    # Summarization returns '' (API error path) → never raise. With no cached
    # summary the older turns come back VERBATIM under a visible notice; '' used
    # to mean "N earlier turns omitted" with no word why (audit).
    monkeypatch.setattr(tc, "summarize_older", lambda older, **k: "")
    store = _FakeStore()
    out = tc.rolling_summary(store, "web:1", _msgs(40), recent_n=16)
    assert out.startswith("⚠ Summary of earlier turns unavailable")
    assert store.set_calls == 0  # nothing bad cached


# ---- F4: incremental rolling summary ------------------------------------
#
# The bug this closes: `summarize_older` used to feed the model
# `_render(older)[:24000]` — a HEAD cut of the WHOLE older history. Past ~24K
# chars of pre-window history, everything after the cut was invisible to the
# summarizer forever, so a constraint stated mid-thread landed in NEITHER the
# summary nor the 16 verbatim recents. These pin both halves of the fix:
# fold-forward chunking on a cold build, and a watermark-bounded delta on a
# refresh.

class _RecordingClient:
    """Captures every summarizer call so a test can assert what the model
    was actually shown — the only way to prove nothing was dropped."""

    def __init__(self, reply="SUMMARY"):
        self.seen: list[str] = []
        self.reply = reply
        self.messages = self

    def create(self, **kw):
        self.seen.append(kw["messages"][0]["content"])
        text = self.reply(len(self.seen)) if callable(self.reply) else self.reply

        class _B:
            type = "text"

        b = _B()
        b.text = text

        class _R:
            pass

        r = _R()
        r.content = [b]
        return r


def _route(monkeypatch, client):
    """Hand summarize_older ``client`` through the ONE seam it has — the
    router's cached client (intelligence._cached) — and capture every spend
    record (no injected-client path that skips the ledger)."""
    from neo.core import intelligence as _intel
    from neo.core import spawn_options as _so

    class _D:
        attempt_id = "att-test"
        authorized = True
    spent = []
    monkeypatch.setattr(_intel, "_cached", lambda kind, timeout, requester=None, **kw: (client, _D()))
    monkeypatch.setattr(_so, "record_api_spend", lambda **kw: spent.append(kw))
    return spent


def test_summarize_older_sees_history_past_the_24k_head_cut(monkeypatch):
    # 60 messages, ~1K each ≈ 60K chars: three times the per-call cap. The
    # constraint sits at message 20 — comfortably past the old head cut.
    msgs = [tc.normalize("alex", f"filler {i} " + ("x" * 1000)) for i in range(60)]
    msgs[20] = tc.normalize("alex", "CONSTRAINT: never touch the .env files")
    client = _RecordingClient()
    spent = _route(monkeypatch, client)
    tc.summarize_older(msgs, requester=WHO)
    # every window is a paid call, and every one is on the ledger once
    assert len(spent) == len(client.seen)
    assert len({kw["attempt_id"] for kw in spent}) == len(spent)

    assert len(client.seen) > 1, "a >24K history must be folded, not truncated"
    assert any("CONSTRAINT: never touch the .env files" in c for c in client.seen)
    # and the LAST message is in there too — the tail used to be as lost as
    # the middle once the head cut landed
    assert any("filler 59" in c for c in client.seen)
    # every individual call still respects the per-call cap
    assert all(len(c) <= tc.SUMMARY_INPUT_CAP * 2 for c in client.seen)


def test_summarize_older_folds_the_previous_summary_forward(monkeypatch):
    msgs = [tc.normalize("alex", "newly said thing")]
    client = _RecordingClient()
    spent = _route(monkeypatch, client)
    out = tc.summarize_older(msgs, prev_summary="EARLIER: keep the themes", requester=WHO)
    assert [kw["purpose"] for kw in spent] == ["thread_summary"]
    assert out == "SUMMARY"
    assert len(client.seen) == 1
    sent = client.seen[0]
    assert "EARLIER: keep the themes" in sent   # carried into the call
    assert "newly said thing" in sent


def test_summarize_older_empty_delta_keeps_the_previous_summary(monkeypatch):
    client = _RecordingClient()
    _route(monkeypatch, client)
    out = tc.summarize_older([], prev_summary="EARLIER: keep the themes", requester=WHO)
    assert out == "EARLIER: keep the themes"
    assert client.seen == []      # no model call for nothing


def test_summarize_older_failure_keeps_the_previous_summary(monkeypatch):
    class _Boom:
        messages = property(lambda self: self)

        def create(self, **kw):
            raise RuntimeError("api down")

    _route(monkeypatch, _Boom())
    out = tc.summarize_older([tc.normalize("alex", "x")], requester=WHO,
                             prev_summary="EARLIER: keep the themes")
    assert out == "EARLIER: keep the themes"   # fails open, never a partial lie


def test_rolling_summary_refresh_only_summarizes_the_delta(monkeypatch):
    calls = []

    def _fake(older, **k):
        calls.append((len(older), k.get("prev_summary", "")))
        return f"SUMMARY {len(calls)}"

    monkeypatch.setattr(tc, "summarize_older", _fake)
    store = _FakeStore()

    # Cold build at 40 msgs: older = 24, no watermark → full rebuild.
    tc.rolling_summary(store, "web:1", _msgs(40), recent_n=16, refresh_every=8)
    assert calls[0] == (24, "")
    assert store.rows["web:1"]["upto_count"] == 24

    # +8 older msgs → refresh, but only the 8 NEW ones, carrying the cached
    # summary forward. Before F4 this re-rendered all 32 and head-cut at 24K.
    tc.rolling_summary(store, "web:1", _msgs(48), recent_n=16, refresh_every=8)
    assert calls[1] == (8, "SUMMARY 1")
    assert store.rows["web:1"]["upto_count"] == 32


def test_rolling_summary_does_not_advance_the_watermark_on_failure(monkeypatch):
    # summarize_older fails OPEN by returning the summary it was handed. If
    # rolling_summary then stamped the new watermark, those messages would be
    # skipped forever on the next refresh — the exact hole F4 closes.
    monkeypatch.setattr(tc, "summarize_older", lambda older, **k: "SUMMARY 1")
    store = _FakeStore()
    tc.rolling_summary(store, "web:1", _msgs(40), recent_n=16, refresh_every=8)
    assert store.rows["web:1"]["upto_count"] == 24

    tc.rolling_summary(store, "web:1", _msgs(48), recent_n=16, refresh_every=8)
    assert store.rows["web:1"]["upto_count"] == 24   # unchanged — nothing learned


def test_rolling_summary_never_feeds_a_delta_from_a_stale_watermark(monkeypatch):
    # Rows deleted: the watermark now outruns the history, so the cached
    # summary is no longer a summary of a PREFIX of it and slicing
    # ``older[upto:]`` would hand the model an EMPTY delta while advancing
    # the watermark again. The incremental path must never be entered here.
    seen = []
    monkeypatch.setattr(
        tc, "summarize_older",
        lambda older, **k: seen.append((len(older), k.get("prev_summary", ""))) or "S2",
    )
    store = _FakeStore()
    store.rows["web:1"] = {"summary": "STALE", "upto_count": 500}
    out = tc.rolling_summary(store, "web:1", _msgs(40), recent_n=16, refresh_every=8)
    # The freshness check short-circuits first (a watermark ahead of the
    # history is by definition not stale), so nothing is re-summarized and
    # the cached text stands — a superset summary, never a wrong one.
    assert out == "STALE"
    assert seen == []
    assert store.set_calls == 0


# ---- F4: shaped cold context (ECHO_CONTEXT_COMPACT) ---------------------

def _long(tag, n=40_000):
    return tc.normalize("alex", tag + ("x" * n))


def test_build_thread_context_is_byte_identical_with_the_flag_off(monkeypatch):
    monkeypatch.delenv("ECHO_CONTEXT_COMPACT", raising=False)
    msgs = [_long("ORIGINAL")] + _msgs(40, start=1) + [_long("RECENT")]
    before = tc.build_thread_context(msgs, "latest", surface="web", recent_n=16)
    after = tc.build_thread_context(
        msgs, "latest", surface="web", recent_n=16, pinned="",
    )
    assert before == after
    assert "elided" not in before          # nothing shaped at all


def test_shaped_context_elides_fat_recents_but_not_the_newest(monkeypatch):
    monkeypatch.setenv("ECHO_CONTEXT_COMPACT", "1")
    msgs = _msgs(30) + [_long("FAT-MIDDLE"), tc.normalize("echo", "short")] \
        + [_long("NEWEST")]
    out = tc.build_thread_context(msgs, "latest ask", surface="web", recent_n=16)
    assert "chars elided" in out                      # the fat middle shrank
    assert "NEWEST" in out and out.count("x" * 30_000) >= 1  # newest kept whole
    assert "latest ask" in out


def test_shaped_context_never_elides_the_original_ask(monkeypatch):
    # Short thread: the window IS the whole thread, so msgs[0] is the ask.
    monkeypatch.setenv("ECHO_CONTEXT_COMPACT", "1")
    msgs = [_long("ORIGINAL SPEC"), _long("middle"), tc.normalize("echo", "ok")]
    out = tc.build_thread_context(msgs, "latest", surface="web", recent_n=16)
    assert msgs[0]["text"] in out        # verbatim, all 40K of it
    assert "chars elided" in out         # but the middle was shaped


def test_pinned_block_lands_between_the_summary_and_the_recents(monkeypatch):
    monkeypatch.setenv("ECHO_CONTEXT_COMPACT", "1")
    msgs = [tc.normalize("alex", "ORIGINAL SPEC")] + _msgs(40, start=1)
    out = tc.build_thread_context(
        msgs, "latest ask", surface="web", recent_n=16,
        older_summary="INVARIANT: keep the themes",
        pinned="PINNED FACTS:\n- d1 (email) — pending",
    )
    assert out.index("INVARIANT: keep the themes") \
        < out.index("PINNED FACTS:") \
        < out.index("Most recent turns")
    assert "d1 (email) — pending" in out


# ---- the "Latest message from <who>:" marker ---------------------------

def test_marker_names_the_latest_sender():
    msgs = [tc.normalize("alex", "kick it off")]
    out = tc.build_thread_context(
        msgs, "I have retriggered it", surface="web",
        latest_author="Finley Example",
    )
    assert "---\nLatest message from Finley Example:\nI have retriggered it" in out
    assert "Latest message from Alex:" not in out


def test_marker_defaults_to_owner_for_callers_that_do_not_say():
    """Byte-compat: a caller that passes no sender gets the legacy scaffold."""
    msgs = [tc.normalize("alex", "kick it off")]
    assert "---\nLatest message from Alex:\n" in tc.build_thread_context(
        msgs, "and now?", surface="web")
    # ...on the long-thread branch too,
    assert "---\nLatest message from Alex:\n" in tc.build_thread_context(
        _msgs(40), "and now?", surface="web", recent_n=16)
    # ...and on the work-state-only branch (no prior messages at all).
    assert "---\nLatest message from Alex:\n" in tc.build_thread_context(
        [], "and now?", surface="web", work_state="WORK STATE: x")


def test_marker_names_the_sender_on_every_branch():
    assert "Latest message from Blair Example:" in tc.build_thread_context(
        _msgs(40), "and now?", surface="web", recent_n=16,
        latest_author="Blair Example")
    assert "Latest message from Blair Example:" in tc.build_thread_context(
        [], "and now?", surface="web", work_state="WORK STATE: x",
        latest_author="Blair Example")


def test_marker_name_stays_parseable_by_its_own_parsers():
    """The marker is parsed back out downstream with
    ``Latest message from [^\\n:]{1,80}:``. A name carrying a colon or a
    newline must not be able to emit a marker nothing can find again."""
    out = tc.build_thread_context(
        [tc.normalize("alex", "x")], "hi", surface="web",
        latest_author="Dr. Evil: the\nSecond",
    )
    import re
    found = re.findall(r"Latest message from ([^\n:]{1,80}):", out)
    assert found == ["Dr. Evil the Second"]
    assert tc._marker_name("   ") == "Alex"
    assert len(tc._marker_name("N" * 300)) == 80


# ---- feed_author --------------------------------------------------------
#
# The feeds that carry a `bot` flag instead of a Neo author id
# (recall_summary's recaps, topic_router's candidate messages) built their own
# label and so kept saying "Alex" after normalize stopped. They share this one
# now, so the rule cannot drift apart again.

def test_feed_author_keeps_the_real_human():
    assert tc.feed_author("Finley Example") == "Finley Example"
    assert tc.feed_author("blair@example.com") == "blair@example.com"
    assert tc.feed_author("blair@example.com", display="Blair Example") == (
        "Blair Example")


def test_feed_author_reads_echo_rows_as_echo():
    for a in tc.ECHO_AUTHOR_IDS:
        assert tc.feed_author(a) == "Echo"
        assert tc.feed_author(a, display="Finley Example") == "Echo"


def test_feed_author_bot_flag_only_decides_an_empty_author():
    """An empty author is Neo's row when the feed flagged it as the bot's,
    and the legacy single-user human otherwise."""
    assert tc.feed_author("", bot=True) == "Echo"
    assert tc.feed_author(None, bot=True) == "Echo"
    assert tc.feed_author("", bot=False) == "Alex"
    assert tc.feed_author("alex", bot=False) == "Alex"
    # A named human is never relabelled by the flag.
    assert tc.feed_author("Finley Example", bot=True) == "Finley Example"


def test_normalize_and_feed_author_agree():
    for a in ("alex", "", "Finley Example", "echo", "vulcan", "blair@x.com"):
        assert tc.normalize(a, "x")["author"] == tc.feed_author(a)
