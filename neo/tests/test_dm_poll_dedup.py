"""Regression tests for the dm-poll ↔ socket-mode dedup ledger
(ticket: dm-poll-dedup-with-socket-mode).

The failure this covers: socket-mode delivers a reply at T=0 and spawns
Claude with resume=True and the full history. Under a minute later dm-poll
backfills the same message and spawns a SECOND Claude run with resume=False
and almost no history (the first run hasn't yet persisted its session
mapping). The second run then tells the user it has no context.

Pins the contract:
  1. processed_events ledger exists on Store, indexed by
     (channel_id, event_ts), persisted across restarts in state.db.
  2. Both socket-mode AND dm-poll call store.claim_event before
     dispatching `_process`. INSERT OR IGNORE makes the check + claim
     atomic so even a simultaneous arrival can't both win.
  3. The boot-time reaper prunes processed_events rows older than 1h.
  4. _process uses store.get_or_create_session to write the session
     mapping atomically, so two parallel dispatches on the same thread
     reuse the same UUID (resume=True) instead of minting two.
"""
from __future__ import annotations

import sys
import tempfile
import threading
import time
from pathlib import Path


from neo.core.storage import Store  # noqa: E402


# ----- Helpers ------------------------------------------------------------

def _fresh_store(tmp_path: Path) -> Store:
    return Store(tmp_path / "state.db")


def _bot_source() -> str:
    return (Path(__file__).resolve().parents[2] / "neo/channels/slack/bot.py").read_text()


# ----- Schema --------------------------------------------------------------

def test_processed_events_table_created_on_store_init(tmp_path):
    """Store() must materialize the processed_events table + its
    processed_at index on init, even on a brand-new SQLite file."""
    store = _fresh_store(tmp_path)
    import sqlite3
    with sqlite3.connect(store.db_path) as c:
        tables = {r[0] for r in c.execute(
            "SELECT name FROM sqlite_master WHERE type='table'"
        ).fetchall()}
    assert "processed_events" in tables, (
        "processed_events table must be created so dedup ledger survives "
        "bot restarts (acceptance criterion 2)"
    )
    with sqlite3.connect(store.db_path) as c:
        idx_names = {r[0] for r in c.execute(
            "SELECT name FROM sqlite_master WHERE type='index' "
            "AND tbl_name = 'processed_events'"
        ).fetchall()}
    assert any("processed_at" in n for n in idx_names), (
        "processed_at index required so the reaper can scan only the "
        "tail of the ledger, not the full table"
    )


# ----- claim_event semantics ----------------------------------------------

def test_dedup_socketmode_first_then_dmpoll(tmp_path):
    """The exact 23:52-23:53 failure: socket-mode delivers at T=0,
    dm-poll backfills the same message at T=55s, the second claim must
    return the prior socket-mode row (caller logs dedup-skip + skips
    dispatch).
    """
    store = _fresh_store(tmp_path)
    channel = "D0EXAMPLE01"
    ts = "1700007000.007100"

    first = store.claim_event(
        channel_id=channel, event_ts=ts,
        ingest_path="socket_mode", now=1779234755,
    )
    assert first is None, "first claim must succeed (ledger empty)"

    # Ledger now has the row, attributed to socket-mode.
    rec = store.get_processed_event(channel_id=channel, event_ts=ts)
    assert rec is not None
    assert rec["ingest_path"] == "socket_mode"

    # dm-poll fires 55s later — must NOT win the claim.
    second = store.claim_event(
        channel_id=channel, event_ts=ts,
        ingest_path="dm_poll", now=1779234810,
    )
    assert second is not None, (
        "second claim must return the prior row so caller can log "
        "dedup-skip; got None which would cause duplicate dispatch"
    )
    assert second["ingest_path"] == "socket_mode", (
        "second claim must report the WINNING ingest path (socket_mode), "
        "not the losing one — so the dedup-skip log line is accurate"
    )

    # Ledger still attributes to socket-mode, not dm-poll.
    rec2 = store.get_processed_event(channel_id=channel, event_ts=ts)
    assert rec2["ingest_path"] == "socket_mode"
    assert rec2["processed_at"] == 1779234755


def test_dedup_dmpoll_first_then_socketmode(tmp_path):
    """Symmetric case: dm-poll happens to fire before socket-mode (rare
    but possible — socket-mode events can lag the WS). The second claim
    must return the prior dm-poll row."""
    store = _fresh_store(tmp_path)
    channel = "D0EXAMPLE01"
    ts = "1700007000.007100"

    first = store.claim_event(
        channel_id=channel, event_ts=ts,
        ingest_path="dm_poll", now=1779234810,
    )
    assert first is None, "first dm-poll claim must succeed"

    second = store.claim_event(
        channel_id=channel, event_ts=ts,
        ingest_path="socket_mode", now=1779234812,
    )
    assert second is not None, (
        "socket-mode arrival after dm-poll must see the prior row"
    )
    assert second["ingest_path"] == "dm_poll"


def test_dedup_persists_across_store_reopen(tmp_path):
    """Acceptance criterion 2: ledger survives bot restarts (it lives in
    state.db, not /tmp memory). Re-opening Store on the same db_path
    must still see the claim."""
    db_path = tmp_path / "state.db"
    store1 = Store(db_path)
    store1.claim_event(
        channel_id="D1", event_ts="t1",
        ingest_path="socket_mode", now=int(time.time()),
    )

    # Simulate a bot restart — same db file, fresh Store instance.
    store2 = Store(db_path)
    prior = store2.claim_event(
        channel_id="D1", event_ts="t1",
        ingest_path="dm_poll", now=int(time.time()),
    )
    assert prior is not None, (
        "restart must NOT clear the ledger — dm-poll's first tick "
        "after restart would otherwise re-process every recent message"
    )
    assert prior["ingest_path"] == "socket_mode"


# ----- Reaper prunes the ledger -------------------------------------------

def test_dedup_expires_after_window(tmp_path):
    """Acceptance criterion 3: rows older than 1h are pruned by the
    existing reaper (no unbounded growth). After prune, a new claim for
    the same (channel, ts) proceeds normally."""
    store = _fresh_store(tmp_path)
    channel = "D1"
    ts = "1.0"
    now = int(time.time())

    # Old row — older than the 1h cutoff
    store.claim_event(
        channel_id=channel, event_ts=ts,
        ingest_path="socket_mode", now=now - 7200,  # 2h ago
    )
    # Fresh row — should survive
    store.claim_event(
        channel_id="D1", event_ts="2.0",
        ingest_path="dm_poll", now=now - 60,
    )

    pruned = store.prune_processed_events(older_than_secs=3600, now=now)
    assert pruned == 1, "exactly the 2h-old row should be pruned"

    # Fresh row still present
    assert store.get_processed_event(
        channel_id="D1", event_ts="2.0",
    ) is not None

    # Pruned (channel, ts) can be re-claimed fresh
    refreshed = store.claim_event(
        channel_id=channel, event_ts=ts,
        ingest_path="dm_poll", now=now,
    )
    assert refreshed is None, (
        "after a stale row is pruned, a fresh claim for the same "
        "(channel, ts) must succeed — otherwise dedup would block real "
        "re-deliveries (e.g. Alex sending the same text hours later)"
    )


def test_reaper_invokes_prune_processed_events(tmp_path):
    """Acceptance criterion 3: the existing boot-time reaper must call
    prune_processed_events. Verify via bot.py source so we don't have
    to import the full slack_bolt stack just to assert wiring."""
    src = _bot_source()
    reaper_idx = src.find("def recover_orphaned_tasks(")
    assert reaper_idx > 0
    body_end = src.find("\ndef ", reaper_idx + 1)
    body = src[reaper_idx:body_end]
    assert "prune_processed_events" in body, (
        "boot-time reaper must call store.prune_processed_events so the "
        "ledger doesn't grow unbounded across restarts"
    )


# ----- Atomic session mapping ---------------------------------------------

def test_session_mapping_written_atomically(tmp_path):
    """Acceptance criterion: two concurrent `_process` calls for the
    same thread must converge on the same session uuid.

    Simulates the race: two threads call get_or_create_session at the
    same time, both with `default_session_uuid=` set to their freshly
    minted UUID. Only one's UUID should win; the other must pick up
    the winner's value so its Claude spawn does resume=True with full
    history (not resume=False with 185 chars like the failure mode).
    """
    store = _fresh_store(tmp_path)
    thread_ts = "1700007000.007100"

    results: dict[str, tuple[str, bool]] = {}
    barrier = threading.Barrier(2)

    def _worker(name: str, candidate: str):
        # Ensure both workers arrive at the insert at the same moment
        # so the race actually happens, not "first thread finishes
        # before second starts".
        barrier.wait()
        session_uuid, was_created = store.get_or_create_session(
            thread_ts,
            channel_id="D0EXAMPLE01", user_id="UEXAMPLE01",
            now=int(time.time()),
            default_session_uuid=candidate,
            thread_kind="echo_dm",
        )
        results[name] = (session_uuid, was_created)

    candidate_a = "00000000-0000-0000-0000-aaaaaaaaaaaa"
    candidate_b = "00000000-0000-0000-0000-bbbbbbbbbbbb"
    ta = threading.Thread(target=_worker, args=("a", candidate_a))
    tb = threading.Thread(target=_worker, args=("b", candidate_b))
    ta.start(); tb.start()
    ta.join(); tb.join()

    uuid_a, created_a = results["a"]
    uuid_b, created_b = results["b"]
    assert uuid_a == uuid_b, (
        "both concurrent dispatches must read the SAME session uuid; "
        f"got a={uuid_a} b={uuid_b}. The race-broken path would mint a "
        "second uuid for the loser, producing the resume=False second "
        "spawn that triggered the 23:53 'I don't have the context' bug"
    )
    # Exactly one of the workers won the insert
    assert (created_a, created_b) in ((True, False), (False, True)), (
        "exactly one worker must observe was_created=True (the one "
        "whose candidate UUID was inserted); the other must observe "
        f"was_created=False — got created_a={created_a}, "
        f"created_b={created_b}"
    )

    # And the winning UUID must be one of the two candidates (not some
    # third value from a stale row).
    assert uuid_a in (candidate_a, candidate_b)


def test_get_or_create_session_returns_existing_on_second_call(tmp_path):
    """Sequential (not concurrent) sanity: once a row exists,
    get_or_create_session must NOT overwrite it with the new caller's
    default. The second caller picks up the first's UUID and
    was_created is False."""
    store = _fresh_store(tmp_path)
    thread_ts = "1.0"
    now = int(time.time())

    uuid1, created1 = store.get_or_create_session(
        thread_ts,
        channel_id="D", user_id="U",
        now=now,
        default_session_uuid="UUID-FIRST",
        thread_kind="echo_dm",
    )
    assert created1 is True
    assert uuid1 == "UUID-FIRST"

    uuid2, created2 = store.get_or_create_session(
        thread_ts,
        channel_id="D", user_id="U",
        now=now + 1,
        default_session_uuid="UUID-SECOND",
        thread_kind="echo_dm",
    )
    assert created2 is False
    assert uuid2 == "UUID-FIRST", (
        "second call must reuse the first's UUID so `claude --resume` "
        "continues the existing session — minting a fresh UUID here is "
        "exactly the bug we're fixing"
    )


# ----- Wiring checks on bot.py source -------------------------------------
#
# These tests read bot.py as text rather than importing it so they can
# run cleanly in worktrees that lack a valid Slack workspace token. The
# slack_bolt App() ctor calls auth.test at module-load time, which fails
# in agent environments where SLACK_BOT_TOKEN is intentionally blanked.

def test_socket_mode_handler_consults_dedup_ledger():
    """on_message must call _try_claim_event with ingest_path="socket_mode"
    BEFORE spawning the _process worker thread."""
    src = _bot_source()
    handler_idx = src.find("def on_message(")
    assert handler_idx > 0
    next_def = src.find("\n@app.", handler_idx + 1)
    body = src[handler_idx:next_def] if next_def > 0 else src[handler_idx:]
    claim_idx = body.find('_try_claim_event(event, ingest_path="socket_mode"')
    spawn_idx = body.find("threading.Thread(target=_process")
    assert claim_idx > 0, (
        "on_message must call _try_claim_event with the socket_mode "
        "ingest_path so dm-poll can detect the duplicate"
    )
    assert spawn_idx > 0
    assert claim_idx < spawn_idx, (
        "claim must happen BEFORE the worker thread is spawned, "
        "otherwise the second ingest path could spawn its own worker "
        "before the first one claims the ledger row"
    )


def test_dm_poll_consults_dedup_ledger():
    """The dm-poll loop must call _try_claim_event with
    ingest_path="dm_poll" BEFORE spawning _process for each backfilled
    message."""
    src = _bot_source()
    poller_idx = src.find("def _start_dm_message_poller(")
    assert poller_idx > 0
    next_def = src.find("\ndef _start_heartbeat_prober", poller_idx + 1)
    body = src[poller_idx:next_def] if next_def > 0 else src[poller_idx:]
    assert '_try_claim_event(' in body and '"dm_poll"' in body, (
        "dm-poll must call _try_claim_event(ingest_path='dm_poll') so "
        "socket-mode delivered messages aren't re-processed 60s later"
    )


def test_dedup_helper_logs_skip_with_prior_ingest_path():
    """Acceptance criterion: dedup-skip log line names the prior
    ingest path so we can see how often dm-poll lands after
    socket-mode (the telemetry the ticket asks for)."""
    src = _bot_source()
    helper_idx = src.find("def _try_claim_event(")
    assert helper_idx > 0
    next_def = src.find("\ndef _process(", helper_idx + 1)
    body = src[helper_idx:next_def] if next_def > 0 else src[helper_idx:]
    assert "dedup-skip" in body, (
        "the dedup-skip log signature must match the format the ticket "
        "specified so log greps stay stable"
    )
    assert 'prior.get("ingest_path")' in body or 'prior["ingest_path"]' in body, (
        "the log line must include the prior ingest path so we can tell "
        "socket-mode-then-dm-poll from the reverse case"
    )


def test_process_uses_atomic_session_lookup():
    """_process must call get_or_create_session (not the old non-atomic
    get_session + str(uuid.uuid4()) + save_session-at-end pattern)."""
    src = _bot_source()
    proc_idx = src.find("def _process(")
    assert proc_idx > 0
    next_def = src.find("\ndef ", proc_idx + 1)
    body = src[proc_idx:next_def] if next_def > 0 else src[proc_idx:]
    assert "get_or_create_session" in body, (
        "_process must use the atomic get_or_create_session so two "
        "parallel dispatches on the same thread converge on one UUID"
    )


def test_no_poller_starts_work_without_the_access_list():
    """A direct message found by a poller is checked like any other: someone
    removed from Neo could still be answered through this path."""
    src = _bot_source()
    for name in ("_start_dm_message_poller", "_start_app_mention_poller"):
        at = src.find(f"\ndef {name}(")
        assert at > 0, name
        end = src.find("\ndef ", at + 1)
        body = src[at:end]
        assert "target=_process_if_allowed" in body, name
        assert "target=_process," not in body, name
