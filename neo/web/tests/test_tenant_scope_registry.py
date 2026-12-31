"""Tenant-scope enforcement scaffolding (Phase 1).

If ScopedStore's __getattr__ silently delegates ANY method it doesn't
override to the raw Store, an unknown method means an unscoped read. Phase 1 flips the default: every public Store
method must be classified (overridden / SCOPE_SAFE / SCOPE_PENDING), an
unclassified or pending delegation is telemetry in warn mode and
UnscopedReadError in raise mode, and this file is the CI ratchet that keeps
the classification exhaustive forever: a new Store method fails here until
its author decides what it is.

Also pins the two-owner leak harness for the existing scoped overrides —
seed rows for owners A and B, call every override as A, assert zero B rows —
which is what keeps a future "safe" classification honest.
"""
from __future__ import annotations

import inspect
import sys
import time
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(ROOT))

from neo.core import storage  # noqa: E402

ALEX = "alex@example.com"
OTHER = "teammate@example.com"


# Constructors/factories live outside the classification: they return a
# store, they don't read one. for_owner is overridden on ScopedStore anyway.
INFRA = {"system", "for_owner"}


def _store_methods() -> set[str]:
    return {
        name
        for name in dir(storage.Store)
        if not name.startswith("_")
        and callable(getattr(storage.Store, name))
    } - INFRA


def _overridden() -> set[str]:
    return {
        name
        for name, member in vars(storage.ScopedStore).items()
        if not name.startswith("_") and inspect.isfunction(member)
    }


# --------------------------------------------------------------------------- #
# The ratchet: every public Store method is classified, exactly once.          #
# --------------------------------------------------------------------------- #

def test_every_store_method_is_classified():
    store = _store_methods()
    overridden = _overridden()
    safe = set(storage.ScopedStore.SCOPE_SAFE)
    pending = set(storage.ScopedStore.SCOPE_PENDING)

    system = set(storage.ScopedStore.SCOPE_SYSTEM_ONLY)

    classified = overridden | safe | pending | system
    unclassified = store - classified
    assert not unclassified, (
        "New public Store method(s) with no tenant-scope classification: "
        f"{sorted(unclassified)}. Add each to ScopedStore.SCOPE_SAFE (after "
        "auditing it is tenant-neutral) or override it with an owner-scoped "
        "variant (preferred for anything touching owner/task data). "
        "See docs/tenant-scope-triage.md."
    )


def test_classification_sets_are_disjoint():
    overridden = _overridden()
    safe = set(storage.ScopedStore.SCOPE_SAFE)
    pending = set(storage.ScopedStore.SCOPE_PENDING)
    system = set(storage.ScopedStore.SCOPE_SYSTEM_ONLY)
    assert not (safe & pending), sorted(safe & pending)
    assert not (safe & overridden), sorted(safe & overridden)
    assert not (pending & overridden), sorted(pending & overridden)
    assert not (system & pending), sorted(system & pending)
    assert not (system & safe), sorted(system & safe)
    assert not (system & overridden), sorted(system & overridden)


def test_classification_names_are_real_methods():
    """A typo'd or deleted name in a registry is dead weight that masks the
    ratchet — every entry must name a live public Store method."""
    store = _store_methods()
    stale = (set(storage.ScopedStore.SCOPE_SAFE)
             | set(storage.ScopedStore.SCOPE_PENDING)
             | set(storage.ScopedStore.SCOPE_SYSTEM_ONLY)) - store
    assert not stale, f"Registry names with no Store method behind them: {sorted(stale)}"


# --------------------------------------------------------------------------- #
# Modes: warn delegates + logs once; raise refuses; SAFE is always silent.     #
# --------------------------------------------------------------------------- #

@pytest.fixture()
def scoped(tmp_path, monkeypatch):
    monkeypatch.setenv("ECHO_PRIMARY_USER", ALEX)
    st = storage.Store(tmp_path / "state.db")
    storage.ScopedStore._unscoped_seen.clear()
    storage.ScopedStore._violation_tally.clear()  # process-wide throttle state
    return st.for_owner(OTHER)


def _make_pending(scoped, monkeypatch, name: str):
    """Put a throwaway method on the base store and declare it PENDING.

    Deliberately synthetic: an earlier version of these tests named a real
    pending method (list_users), so the Phase 2 burn-down broke the mode
    tests the moment that method got scoped. The modes are what's under
    test here, not the registry's current contents — the exhaustiveness
    ratchet above covers those."""
    setattr(scoped._base, name, lambda *a, **k: "delegated")
    monkeypatch.setattr(storage.ScopedStore, "SCOPE_PENDING",
                        frozenset({name}), raising=False)


def test_warn_mode_delegates_and_logs_once(scoped, monkeypatch, caplog):
    monkeypatch.setenv("ECHO_SCOPE_ENFORCE", "warn")
    _make_pending(scoped, monkeypatch, "pending_probe_warn")
    with caplog.at_level("WARNING"):
        assert scoped.pending_probe_warn() == "delegated"
        scoped.pending_probe_warn()
    hits = [r for r in caplog.records
            if "Store.pending_probe_warn" in r.getMessage()]
    assert len(hits) == 1, "warn-once per method per process"
    assert OTHER in hits[0].getMessage()


def test_safe_method_delegates_silently(scoped, monkeypatch, caplog):
    monkeypatch.setenv("ECHO_SCOPE_ENFORCE", "warn")
    with caplog.at_level("WARNING"):
        scoped.list_org_domains()
    assert not [r for r in caplog.records if "scope:" in r.getMessage()]


def test_raise_mode_refuses_pending(scoped, monkeypatch):
    monkeypatch.setenv("ECHO_SCOPE_ENFORCE", "raise")
    _make_pending(scoped, monkeypatch, "pending_probe_raise")
    with pytest.raises(storage.UnscopedReadError):
        scoped.pending_probe_raise()
    # SAFE still works in raise mode.
    assert scoped.list_org_domains() == []


def _make_system_only(scoped, monkeypatch, name: str):
    setattr(scoped._base, name, lambda *a, **k: "delegated")
    monkeypatch.setattr(storage.ScopedStore, "SCOPE_SYSTEM_ONLY",
                        frozenset({name}), raising=False)


def test_system_only_refuses_in_raise_mode(scoped, monkeypatch):
    """A reaper reached through a per-user view is a bug in the caller, and
    raise mode says so with its own error rather than the burn-down one."""
    monkeypatch.setenv("ECHO_SCOPE_ENFORCE", "raise")
    _make_system_only(scoped, monkeypatch, "system_probe_raise")
    with pytest.raises(storage.SystemContextRequired) as ei:
        scoped.system_probe_raise()
    assert "Store.system" in str(ei.value)
    # Still catchable as the Phase 1 error, so existing handlers keep working.
    assert isinstance(ei.value, storage.UnscopedReadError)


def test_system_only_delegates_in_warn_mode(scoped, monkeypatch, caplog):
    """Warn mode must not change behaviour — the soak is observation only."""
    monkeypatch.setenv("ECHO_SCOPE_ENFORCE", "warn")
    _make_system_only(scoped, monkeypatch, "system_probe_warn")
    with caplog.at_level("WARNING"):
        assert scoped.system_probe_warn() == "delegated"
    hits = [r for r in caplog.records
            if "Store.system_probe_warn" in r.getMessage()]
    assert len(hits) == 1
    assert "SYSTEM-ONLY" in hits[0].getMessage()


def test_system_only_names_are_not_burn_down_debt():
    """The registries mean different things: PENDING shrinks to zero before
    Phase 3 flips raise mode, SYSTEM_ONLY never does. Pin a few names so a
    later tranche cannot quietly move a reaper into the debt column."""
    system = set(storage.ScopedStore.SCOPE_SYSTEM_ONLY)
    for name in ("sweep_expired_triage_items", "list_orphaned_running_tasks",
                 "expire_old_pending_approvals", "list_due_scheduled_sends"):
        assert name in system, name
        assert name not in storage.ScopedStore.SCOPE_PENDING


def test_scoped_overrides_never_hit_the_flag(scoped, monkeypatch):
    monkeypatch.setenv("ECHO_SCOPE_ENFORCE", "raise")
    # Overridden methods are found on the class, never enter __getattr__.
    assert scoped.list_recent_tasks() == []
    assert scoped.get_task(999999) is None


def test_store_system_constructor(tmp_path):
    st = storage.Store.system(tmp_path / "state.db", reason="unit test")
    assert isinstance(st, storage.Store)
    assert st._system_reason == "unit test"


# --------------------------------------------------------------------------- #
# Two-owner leak harness: every scoped override, called as A, returns 0 B rows #
# --------------------------------------------------------------------------- #

def _task(st: storage.Store, *, owner: str, message: str, n: int) -> int:
    num, _ = st.get_or_create_task(
        thread_ts=f"t-{n}",
        session_uuid=f"s-{n}",
        conversation_id=f"c-{n}",
        local_task_id=str(n),
        user_message=message,
        now=int(time.time()),
        task_kind="dm_claude",
        owner_email=owner,
    )
    return num


@pytest.fixture()
def two_owner(tmp_path, monkeypatch):
    monkeypatch.setenv("ECHO_PRIMARY_USER", ALEX)
    monkeypatch.setenv("ECHO_SCOPE_ENFORCE", "warn")
    st = storage.Store(tmp_path / "state.db")
    mine = _task(st, owner=OTHER, message="my secret rocket plan", n=1)
    theirs = _task(st, owner=ALEX, message="alex secret rocket budget", n=2)
    now = int(time.time())
    st.append_vulcan_message(
        task_number=theirs, author="assistant", source="web",
        body="alex-only transcript body", now=now,
    )
    st.append_vulcan_message(
        task_number=mine, author="assistant", source="web",
        body="teammate transcript body", now=now,
    )
    st.upsert_readai_meeting(
        id="m-alex", title="alex rocket sync",
        start_time_ms=1000, end_time_ms=2000, owner_email=ALEX,
        participants_json=None, summary=None, action_items_json=None,
        transcript=None, report_url=None, fetched_at=now, indexed_at=now,
    )
    return st.for_owner(OTHER), mine, theirs


def test_no_cross_owner_rows(two_owner):
    scoped, mine, theirs = two_owner

    assert scoped.get_task(theirs) is None
    assert scoped.get_task(mine)["task_number"] == mine

    nums = {t["task_number"] for t in scoped.list_recent_tasks(limit=50)}
    assert theirs not in nums and mine in nums

    hits = {t["task_number"] for t in scoped.search_tasks_by_topic("rocket")}
    assert theirs not in hits and mine in hits

    fts = {t["task_number"] for t in scoped.search_tasks_fts("rocket")}
    assert theirs not in fts

    assert scoped.list_vulcan_messages(theirs) == []
    bodies = " ".join(
        m.get("body") or "" for m in scoped.list_vulcan_messages(mine)
    )
    assert "alex-only" not in bodies

    meetings = scoped.readai_meetings_since(0)
    assert all(m.get("owner_email") != ALEX for m in meetings)

    assert scoped.list_thread_tasks() == []  # non-primary: none


def test_live_preview_is_owner_gated(two_owner):
    """F1 live_previews: a scoped store can neither write nor read another
    owner's provisional streamed text (it previews the turn's REPLY — as
    private as the message rows it precedes)."""
    scoped, mine, theirs = two_owner
    now = int(time.time())

    scoped.set_live_preview(theirs, "intruder text", started_at=now, now=now)
    assert scoped._base.get_live_preview(theirs) is None  # write was refused

    scoped._base.set_live_preview(theirs, "alex live text", started_at=now, now=now)
    assert scoped.get_live_preview(theirs) is None        # read is refused

    scoped.set_live_preview(mine, "my live text", started_at=now, now=now)
    assert scoped.get_live_preview(mine)["body"] == "my live text"

    scoped.clear_live_preview(theirs)                     # refused: no effect
    assert scoped._base.get_live_preview(theirs)["body"] == "alex live text"
    scoped.clear_live_preview(mine)
    assert scoped.get_live_preview(mine) is None


def test_no_cross_owner_task_keyed_content(two_owner):
    """Phase 2 tranche 1: task-keyed content tables (message rows, draft
    cards, shares, tool logs) gate through the owner-checked get_task."""
    scoped, mine, theirs = two_owner

    # Delegating wrapper re-dispatches through the scoped get_task.
    assert scoped.get_task_by_number(theirs) is None
    assert scoped.get_task_by_number(mine)["task_number"] == mine

    # Thread-key lookup is owner-gated (theirs lives at thread t-2).
    assert scoped.get_task_by_thread_ts("t-2") is None
    assert scoped.get_task_by_thread_ts("t-1")["task_number"] == mine

    # Batched unread/card reads silently drop invisible tasks.
    assert theirs not in scoped.newest_messages([mine, theirs])
    assert theirs not in scoped.newest_cards([mine, theirs])
    assert mine in scoped.newest_messages([mine, theirs])

    # Per-task content readers return nothing for an invisible task.
    assert scoped.get_vulcan_draft(theirs, "d-1") is None
    assert scoped.get_vulcan_secret_card(theirs, "c-1") is None
    assert scoped.list_task_shares(theirs) == []
    assert scoped.list_turn_tools(theirs) == []

    # Writers refuse rather than write into another owner's thread.
    assert scoped.update_vulcan_draft(theirs, "d-1", body="x") is False
    assert scoped.settle_matching_draft_cards(
        theirs, card_type="email", body="x"
    ) == []


# --------------------------------------------------------------------------- #
# Phase 2 tranche 2: rows keyed by a guessable integer id. Reads hide the      #
# other owner's rows; writers no-op on them; explicit cross-owner args raise.  #
# --------------------------------------------------------------------------- #

@pytest.fixture()
def two_owner_rows(tmp_path, monkeypatch):
    monkeypatch.setenv("ECHO_PRIMARY_USER", ALEX)
    monkeypatch.setenv("ECHO_SCOPE_ENFORCE", "warn")
    st = storage.Store(tmp_path / "state.db")
    now = int(time.time())
    ids = {}
    for who, tag in ((OTHER, "mine"), (ALEX, "alex")):
        ids[f"triage_{tag}"] = st.add_triage_item(
            owner_email=who, priority="high", title=f"{tag} item",
            summary=f"{tag} summary", source_kind="email",
            source_ref=f"ref-{tag}", now=now,
        )
        ids[f"rem_{tag}"] = st.create_reminder(
            user_email=who, text=f"{tag} reminder", next_at=now + 3600,
            tz="America/Los_Angeles", now=now,
        )
        st.upsert_push_subscription(
            user_email=who, endpoint=f"https://push/{tag}",
            p256dh="k", auth="a", ua=None, now=now,
        )
    req = st.create_borrow_request(OTHER, ALEX, "ms_graph")  # OTHER asks ALEX
    ids["borrow_of_alex"] = req["id"]
    req2 = st.create_borrow_request(ALEX, OTHER, "notion")   # ALEX asks OTHER
    ids["borrow_of_mine"] = req2["id"]
    req3 = st.create_borrow_request("third@example.com", ALEX, "clickup")
    ids["borrow_unrelated"] = req3["id"]
    return st, st.for_owner(OTHER), ids


def test_no_cross_owner_row_id_tables(two_owner_rows):
    st, scoped, ids = two_owner_rows
    now = int(time.time())

    # --- triage: reads hide, writers no-op, explicit cross-owner raises.
    assert scoped.get_triage_item(ids["triage_alex"]) is None
    assert scoped.get_triage_item(ids["triage_mine"])["owner_email"] == OTHER
    titles = {t["title"] for t in scoped.list_triage_items(None)}
    assert titles == {"mine item"}
    assert {t["title"] for t in scoped.list_triage_items(ALEX)} == set()
    scoped.dismiss_triage_item(ids["triage_alex"])      # must be a no-op
    assert st.get_triage_item(ids["triage_alex"])["dismissed"] == 0
    scoped.keep_triage_item(ids["triage_alex"], now)    # must be a no-op
    assert st.get_triage_item(ids["triage_alex"])["keep"] == 0
    assert scoped.dismiss_all_triage_items(ALEX) == 0
    with pytest.raises(ValueError):
        scoped.add_triage_item(owner_email=ALEX, priority="low", title="x",
                               summary="x", source_kind="email",
                               source_ref="r", now=now)
    assert scoped.dismiss_all_triage_items(None) == 1   # clears only its own

    # --- reminders.
    assert scoped.get_reminder(ids["rem_alex"]) is None
    assert scoped.get_reminder(ids["rem_mine"])["user_email"] == OTHER
    assert {r["text"] for r in scoped.list_reminders()} == {"mine reminder"}
    assert scoped.list_reminders(user_email=ALEX) == []
    due = scoped.list_due_reminders(now + 7200)
    assert all(r["user_email"] == OTHER for r in due) and due
    scoped.complete_reminder(ids["rem_alex"], fired_at=now)   # no-op
    assert st.get_reminder(ids["rem_alex"])["status"] == "pending"
    scoped.advance_reminder(ids["rem_alex"], next_at=now, fired_at=now)
    assert st.get_reminder(ids["rem_alex"])["last_fired_at"] is None
    assert scoped.cancel_reminder(ids["rem_alex"]) is False
    assert scoped.update_reminder(ids["rem_alex"], text="hacked") is False
    assert st.get_reminder(ids["rem_alex"])["text"] == "alex reminder"
    with pytest.raises(ValueError):
        scoped.create_reminder(user_email=ALEX, text="x", next_at=now,
                               tz="UTC", now=now)
    assert scoped.cancel_reminder(ids["rem_mine"]) is True

    # --- push subscriptions.
    assert {s["endpoint"] for s in scoped.list_push_subscriptions_for_user()} \
        == {"https://push/mine"}
    assert scoped.list_push_subscriptions_for_user(ALEX) == []
    assert scoped.delete_push_subscription("https://push/alex") == 0
    assert st.list_push_subscriptions_for_user(ALEX)  # still there
    with pytest.raises(ValueError):
        scoped.upsert_push_subscription(user_email=ALEX, endpoint="e",
                                        p256dh="k", auth="a", ua=None, now=now)
    assert scoped.delete_push_subscription("https://push/mine") == 1

    # --- borrow requests: visible to either party, resolved only by owner.
    assert scoped.get_borrow_request(ids["borrow_of_alex"])["id"] \
        == ids["borrow_of_alex"]                       # OTHER is requester
    assert scoped.get_borrow_request(ids["borrow_of_mine"])["id"] \
        == ids["borrow_of_mine"]                       # OTHER is owner
    assert scoped.get_borrow_request(ids["borrow_unrelated"]) is None
    assert {r["id"] for r in scoped.list_borrow_requests_by()} \
        == {ids["borrow_of_alex"]}
    assert {r["id"] for r in scoped.list_borrow_requests_for_owner()} \
        == {ids["borrow_of_mine"]}
    assert scoped.list_borrow_requests_by(ALEX) == []
    assert scoped.list_borrow_requests_for_owner(ALEX) == []
    with pytest.raises(ValueError):
        scoped.create_borrow_request(ALEX, OTHER, "slack")
    # OTHER may not resolve a request where ALEX is the credential owner...
    assert scoped.resolve_borrow_request(
        ids["borrow_of_alex"], "approved") is None
    assert st.get_borrow_request(ids["borrow_of_alex"])["status"] == "pending"
    # ...but resolves one aimed at OTHER's own credential, stamped as OTHER.
    done = scoped.resolve_borrow_request(ids["borrow_of_mine"], "denied",
                                         by_email="spoofed@example.com")
    assert done["status"] == "denied" and done["resolved_by"] == OTHER


def test_no_cross_owner_grants_and_aliases(two_owner_rows):
    """Phase 2 tranche 3: connection_grants are never written from
    here and visible only to a party; alias writes may only
    point at the principal."""
    st, scoped, ids = two_owner_rows
    third = "third@example.com"

    # A yes is the owner's tap. This view is what a task gets, so it can write
    # one for nobody, its own person included.
    for owner, provider in ((ALEX, "ms_graph"), (OTHER, "notion")):
        with pytest.raises(ValueError):
            scoped.grant_connection(owner, third, provider)
        assert not st.connection_granted(third, owner, provider)
    st.grant_connection(OTHER, ALEX, "notion")

    # Visibility: a grant between two strangers does not exist for this view.
    st.grant_connection(ALEX, third, "clickup")
    assert scoped.connection_granted(third, ALEX, "clickup") is False
    assert st.connection_granted(third, ALEX, "clickup") is True
    assert scoped.list_connection_grants(owner_email=ALEX) == []
    triples = {(g["owner_email"], g["borrower_email"], g["provider"])
               for g in scoped.list_connection_grants()}
    assert triples == {(OTHER, ALEX, "notion")}
    # Party checks pass through.
    assert scoped.connection_granted(ALEX, OTHER, "notion") is True

    # Revoke: a stranger pair is refused; a party may revoke.
    assert scoped.revoke_connection_grant(ALEX, third, "clickup") is False
    assert st.connection_granted(third, ALEX, "clickup") is True
    assert scoped.revoke_connection_grant(OTHER, ALEX, "notion") is True

    # Aliases: writes only at the principal's own canonical.
    assert scoped.add_alias("shadow alex", ALEX) is False
    assert st.resolve_alias("shadow alex") is None
    assert scoped.add_alias("teammate nickname", OTHER) is True
    assert scoped.resolve_alias("teammate nickname") == OTHER  # SAFE lookup
    st.add_alias("alex nickname", ALEX)
    assert {a["alias"] for a in scoped.list_aliases()} == {"teammate nickname"}
    assert scoped.list_aliases(ALEX) == []


def test_no_cross_owner_task_keyed_writers(two_owner):
    """Phase 2 tranche 4: the long tail of task-keyed writers/readers no-op
    (or return falsy) on a task this owner cannot see."""
    scoped, mine, theirs = two_owner
    base = scoped._base
    now = int(time.time())

    # Writers against the invisible task leave it untouched.
    scoped.update_task(theirs, summary="defaced")
    scoped.set_summary_human(theirs, "defaced")
    scoped.set_provisional_title(theirs, "defaced")
    scoped.lock_title(theirs, "defaced")
    scoped.set_task_model(theirs, "opus")
    t = base.get_task(theirs)
    assert "defaced" not in ((t.get("summary") or "") + (t.get("title") or ""))
    assert not t.get("title_locked")

    # The re-dispatch budget reset gates the same way (it was misfiled as
    # SYSTEM_ONLY until recently, yet the web composer calls it on every
    # user turn — the last warn-mode delegation prod logged before Phase 3).
    assert base.bump_redispatch(theirs) == 1
    scoped.reset_redispatch(theirs)
    assert base.bump_redispatch(theirs) == 2   # invisible task: untouched
    assert base.bump_redispatch(mine) == 1
    scoped.reset_redispatch(mine)
    assert base.bump_redispatch(mine) == 1     # own task: reset took effect

    assert scoped.soft_delete_task(theirs) is False
    assert base.get_task(theirs)["status"] != "deleted"
    assert scoped.soft_delete_task(mine) is True

    # Transcript append refuses; the owner's own task still works.
    assert scoped.append_vulcan_message(
        task_number=theirs, author="assistant", source="web",
        body="injected", now=now) is None
    assert all("injected" not in (m.get("body") or "")
               for m in base.list_vulcan_messages(theirs))
    assert scoped.append_vulcan_message(
        task_number=mine, author="assistant", source="web",
        body="fine", now=now) is not None

    # Progress notes / scheduled sends / confirm cards gate the same way.
    scoped.set_progress_note(theirs, started_at=now, now=now)
    assert scoped.get_progress_note(theirs) is None
    assert base.get_progress_note(theirs) is None
    scoped.schedule_draft_send(theirs, "d-1", now + 60)
    assert base.get_scheduled_draft_send(theirs, "d-1") is None
    assert scoped.cancel_scheduled_draft_send(theirs, "d-1") is False
    assert scoped.confirm_vulcan_action(theirs, "a-1") is False
    assert scoped.confirm_vulcan_secret(theirs, "c-1") is False
    assert scoped.delete_vulcan_draft(theirs, "d-1") is False

    # Shares: can't share someone else's task; self-checks still work.
    assert scoped.share_task(theirs, "third@example.com") is False
    assert base.list_task_shares(theirs) == []
    assert scoped.share_task(mine, "third@example.com") is True
    shares = base.list_task_shares(mine)
    assert shares and shares[0]["shared_by"] == OTHER  # forced to principal
    assert scoped.task_shared_with(theirs, "third@example.com") is False
    base.share_task(theirs, OTHER)  # system shares alex's task with OTHER
    assert scoped.task_shared_with(theirs, OTHER) is True   # about yourself
    assert scoped.shared_task_numbers() == [theirs]
    assert scoped.shared_task_numbers(ALEX) == []
    assert scoped.unshare_task(theirs, OTHER) is True       # leave a share
    assert scoped.unshare_task(theirs, "third@example.com") is False

    # Read markers pin to the principal.
    with pytest.raises(ValueError):
        scoped.mark_task_read(ALEX, theirs, 1)
    scoped.mark_task_read(OTHER, mine, 1)
    assert scoped.last_reads_for(ALEX) == {}
    assert mine in scoped.last_reads_for()

    # Read.AI rows carry owner_email (fixture seeded m-alex for ALEX).
    assert scoped.get_readai_meeting("m-alex") is None
    assert scoped.has_readai_meeting("m-alex") is False
    assert base.has_readai_meeting("m-alex") is True
    assert scoped.search_readai_meetings("rocket") == []
    with pytest.raises(ValueError):
        scoped.upsert_readai_meeting(
            id="m-2", title="x", start_time_ms=1, end_time_ms=2,
            owner_email=ALEX, participants_json=None, summary=None,
            action_items_json=None, transcript=None, report_url=None,
            fetched_at=now, indexed_at=now)


# --------------------------------------------------------------------------- #
# Tranche 5a: a SHARED task resolves through the scoped view, uniformly.       #
# --------------------------------------------------------------------------- #
#
# Shared tasks should resolve the same way everywhere, not
# only on the routes that run their own task_shared_with check next to the
# scoped store. These tests pin BOTH halves — shared is visible, unshared is
# still invisible — because the whole risk of honoring shares is that it
# turns into "visible to everyone".


def test_shared_task_visible_unshared_still_hidden(two_owner):
    scoped, mine, theirs = two_owner
    base = scoped._base

    # Baseline: not shared -> invisible, every task-gated path closed.
    assert scoped.get_task(theirs) is None
    assert scoped._visible(theirs) is False
    assert scoped.list_vulcan_messages(theirs) == []

    base.share_task(theirs, OTHER, shared_by=ALEX)

    # Shared -> resolves, and the task-gated reads/writes open with it.
    t = scoped.get_task(theirs)
    assert t and t["task_number"] == theirs
    assert scoped._visible(theirs) is True
    bodies = " ".join(m.get("body") or ""
                      for m in scoped.list_vulcan_messages(theirs))
    assert "alex-only transcript body" in bodies
    assert scoped.append_vulcan_message(
        task_number=theirs, author="assistant", source="web",
        body="sharee reply", now=int(time.time())) is not None

    # A THIRD person the task was never shared with still sees nothing.
    third = base.for_owner("third@example.com")
    assert third.get_task(theirs) is None
    assert third.list_vulcan_messages(theirs) == []

    # Revoking the share closes the door again.
    base.unshare_task(theirs, OTHER)
    assert scoped.get_task(theirs) is None
    assert scoped._visible(theirs) is False


def test_sharee_cannot_reshare_or_revoke_others(two_owner):
    """Seeing a task is not owning it: a sharee may not widen the grant.

    Without this, honoring task_shares in get_task would silently promote
    every sharee to a co-owner of the invite list."""
    scoped, mine, theirs = two_owner
    base = scoped._base
    base.share_task(theirs, OTHER, shared_by=ALEX)
    base.share_task(theirs, "third@example.com", shared_by=ALEX)

    assert scoped.get_task(theirs) is not None          # can see it
    assert scoped.share_task(theirs, "fourth@example.com") is False
    assert "fourth@example.com" not in {
        s["email"] for s in base.list_task_shares(theirs)}

    # Can't evict a fellow sharee...
    assert scoped.unshare_task(theirs, "third@example.com") is False
    assert "third@example.com" in {
        s["email"] for s in base.list_task_shares(theirs)}
    # ...but can always remove themselves.
    assert scoped.unshare_task(theirs, OTHER) is True


# --------------------------------------------------------------------------- #
# Tranche 5b: org directory — shared reads, private settings, admin writes.   #
# --------------------------------------------------------------------------- #


@pytest.fixture()
def two_users(tmp_path, monkeypatch):
    monkeypatch.setenv("ECHO_PRIMARY_USER", ALEX)
    monkeypatch.setenv("ECHO_SCOPE_ENFORCE", "warn")
    st = storage.Store(tmp_path / "state.db")
    st.upsert_user(ALEX, "Alex", "microsoft")
    st.upsert_user(OTHER, "Teammate", "google")
    st.set_user_settings(ALEX, {"timezone": "America/New_York"},
                         now=int(time.time()))
    st.set_user_settings(OTHER, {"timezone": "Asia/Tokyo"},
                         now=int(time.time()))
    return st.for_owner(OTHER), st


def test_directory_reads_are_org_shared_but_projected(two_users):
    scoped, base = two_users

    me = scoped.get_user(OTHER)
    assert me["email"] == OTHER
    assert me["provider"] == "google"        # own row is complete
    assert "last_seen_at" in me

    them = scoped.get_user(ALEX)
    assert them is not None                  # org-shared: the person exists
    assert them["name"] == "Alex"
    assert them["role"]
    # ...but auth/activity detail is stripped.
    assert "provider" not in them
    assert "last_seen_at" not in them
    assert set(them) == set(storage.ScopedStore._DIRECTORY_FIELDS)

    # The alias cannot route around the projection.
    assert scoped.get_user_by_email(ALEX) == them

    listed = {u["email"]: u for u in scoped.list_users()}
    assert set(listed) == {ALEX, OTHER}
    assert "provider" not in listed[ALEX]
    assert listed[OTHER]["provider"] == "google"


def test_user_settings_stay_private(two_users):
    scoped, base = two_users

    assert scoped.get_user_settings(OTHER)["timezone"] == "Asia/Tokyo"

    # Someone else's settings never come back — defaults do.
    leaked = scoped.get_user_settings(ALEX)
    assert leaked["timezone"] != "America/New_York"
    assert leaked == base.get_user_settings(None)

    # A bare None means "me", not "anyone".
    assert scoped.get_user_settings(None)["timezone"] == "Asia/Tokyo"

    with pytest.raises(ValueError):
        scoped.set_user_settings(ALEX, {"timezone": "UTC"}, now=int(time.time()))
    assert base.get_user_settings(ALEX)["timezone"] == "America/New_York"

    scoped.set_user_settings(OTHER, {"timezone": "Europe/Paris"},
                             now=int(time.time()))
    assert base.get_user_settings(OTHER)["timezone"] == "Europe/Paris"


def test_membership_writes_are_admin_context_only(two_users):
    scoped, base = two_users
    before = {u["email"] for u in base.list_users()}

    for call in (
        lambda: scoped.upsert_user("new@example.com", "New", "google"),
        lambda: scoped.add_invited_user("new@example.com", "member"),
        lambda: scoped.set_user_role(ALEX, "member"),
        lambda: scoped.remove_user(ALEX),
        lambda: scoped.seed_primary_user("new@example.com"),
    ):
        with pytest.raises(storage.AdminContextRequired):
            call()

    assert {u["email"] for u in base.list_users()} == before
    assert base.get_user(ALEX)["role"]  # role untouched


def test_has_owner_tasks_does_not_probe_other_users(two_owner):
    scoped, mine, theirs = two_owner
    assert scoped.has_owner_tasks(OTHER) is True
    assert scoped.has_owner_tasks(ALEX) is False   # true in base; not for us
    assert scoped._base.has_owner_tasks(ALEX) is True


# --------------------------------------------------------------------------- #
# Tranche 7: task-keyed leftovers, change requests, skills.                    #
# --------------------------------------------------------------------------- #


def test_no_cross_owner_task_keyed_leftovers(two_owner):
    """Every tranche-7 task-keyed writer must no-op on a task this principal
    cannot see, and leave the base row exactly as it was."""
    scoped, mine, theirs = two_owner
    base = scoped._base
    now = int(time.time())

    before = base.get_self_driving(theirs)
    scoped.set_self_driving(theirs, enabled=True, minutes=15, now=now)
    assert base.get_self_driving(theirs) == before
    # ...and the read tells the sharee-less caller nothing either.
    base.set_self_driving(theirs, enabled=True, minutes=15, now=now)
    assert scoped.get_self_driving(theirs)["enabled"] is False
    assert scoped.get_self_driving(mine)["enabled"] is False  # own task, off

    scoped.apply_turn_meta(theirs, summary="stolen summary", now=now)
    assert "stolen" not in (base.get_task(theirs).get("summary") or "")

    scoped.mark_task_pending_callback(theirs, "stolen answer", now)
    row = base.get_task(theirs)
    assert "stolen" not in str(row.get("pending_callback_answer") or "")

    # Message-id-keyed writers: a bare row id must not be a rewrite primitive.
    msg_id = base.list_vulcan_messages(theirs)[0]["id"]
    scoped.update_vulcan_message_body(msg_id, "OVERWRITTEN")
    assert base.list_vulcan_messages(theirs)[0]["body"] == "alex-only transcript body"
    scoped.set_message_turn_tools(msg_id, '["gmail"]')
    assert not (base.list_vulcan_messages(theirs)[0].get("turn_tools_json") or "")

    # The same calls still work on a task we DO own.
    my_msg = base.list_vulcan_messages(mine)[0]["id"]
    scoped.update_vulcan_message_body(my_msg, "edited by me")
    assert base.list_vulcan_messages(mine)[0]["body"] == "edited by me"


def test_task_creation_and_meetings_pin_the_owner(two_owner):
    scoped, mine, theirs = two_owner
    now = int(time.time())

    tn, created = scoped.get_or_create_task(
        thread_ts="t-new", session_uuid="s-new", conversation_id="c-new",
        local_task_id="1", user_message="hello", now=now)
    assert created
    assert (scoped._base.get_task(tn).get("owner_email") or "") == OTHER

    # An explicit cross-owner argument is refused, not quietly rewritten.
    with pytest.raises(ValueError):
        scoped.get_or_create_task(
            thread_ts="t-2", session_uuid="s-2", conversation_id="c-2",
            local_task_id="1", user_message="hi", now=now, owner_email=ALEX)
    with pytest.raises(ValueError):
        scoped.create_meeting_task(
            event_id="e-1", subject="s", start_ms=1, end_ms=2, join_url=None,
            owner_email=ALEX, now=now, due_at=now)

    # find_meeting_task must not become a task-number oracle.
    scoped._base.create_meeting_task(
        event_id="e-alex", subject="alex sync", start_ms=1, end_ms=2,
        join_url=None, owner_email=ALEX, now=now, due_at=now)
    assert scoped.find_meeting_task("e-alex") is None


def test_change_requests_are_requester_scoped(two_owner):
    scoped, mine, theirs = two_owner
    base = scoped._base
    now = int(time.time())

    base.create_change_request(
        request_id="cr-alex", requester_id=ALEX, channel_id=None,
        thread_ts=None, summary="alex only", details=None, now=now)
    scoped.create_change_request(
        request_id="cr-mine", requester_id=None, channel_id=None,
        thread_ts=None, summary="mine", details=None, now=now)

    # Created through the scoped store -> owned by the principal.
    assert base.get_change_request("cr-mine")["requester_id"] == OTHER

    assert scoped.get_change_request("cr-alex") is None
    assert scoped.get_change_request("cr-mine") is not None
    ids = {c["request_id"] for c in scoped.list_change_requests()}
    assert ids == {"cr-mine"}

    # Updating someone else's CR is a no-op on the row.
    scoped.update_change_request("cr-alex", status="done", result="hijacked")
    assert base.get_change_request("cr-alex")["status"] != "done"

    with pytest.raises(ValueError):
        scoped.list_change_requests(requester=ALEX)
    with pytest.raises(ValueError):
        scoped.create_change_request(
            request_id="cr-x", requester_id=ALEX, channel_id=None,
            thread_ts=None, summary="x", details=None, now=now)


def test_skill_toggles_are_per_user(two_owner):
    scoped, mine, theirs = two_owner
    base = scoped._base

    base.set_skill_disabled(user_email=ALEX, skill_name="email", disabled=True)
    assert scoped.list_disabled_skills(ALEX) == set()      # not ours to read
    assert scoped.list_disabled_skills() == set()

    scoped.set_skill_disabled(skill_name="calendaring", disabled=True)
    assert scoped.list_disabled_skills() == {"calendaring"}
    assert base.list_disabled_skills(ALEX) == {"email"}     # untouched

    with pytest.raises(ValueError):
        scoped.set_skill_disabled(user_email=ALEX, skill_name="email",
                                  disabled=False)
    assert base.list_disabled_skills(ALEX) == {"email"}


def test_triage_counts_do_not_span_owners(two_owner):
    scoped, mine, theirs = two_owner
    assert scoped.triage_priority_counts(ALEX) == {"high": 0, "medium": 0, "low": 0}


# --------------------------------------------------------------------------- #
# Tranche 8: per-surface plumbing is a system context, not burn-down debt.     #
# --------------------------------------------------------------------------- #


def test_surface_plumbing_is_system_context():
    """Slack/voice/email session + thread bookkeeping runs in the bot and
    runner processes on the process-wide store. It has no principal, so it
    gets the permanent answer rather than sitting in the debt column waiting
    for an owner-scoped variant nobody will ever write."""
    system = set(storage.ScopedStore.SCOPE_SYSTEM_ONLY)
    pending = set(storage.ScopedStore.SCOPE_PENDING)
    for name in ("get_or_create_session", "save_session", "get_session",
                 "set_thread_summary", "record_pending_recall_summary",
                 "set_pending_share_decision", "list_open_threads_for_user"):
        assert name in system, name
        assert name not in pending, name


def test_scoped_caller_refused_on_real_system_method(scoped, monkeypatch):
    """Raise mode on a REAL name, not a synthetic probe — this is the
    behaviour a Phase 3 flip actually produces for a mis-wired caller."""
    monkeypatch.setenv("ECHO_SCOPE_ENFORCE", "raise")
    with pytest.raises(storage.SystemContextRequired):
        scoped.save_session("thread-1", "uuid-1", 0)


def test_pending_is_empty_the_phase_3_gate():
    """The burn-down is finished, and this is what keeps it finished.

    Phase 3 flips ECHO_SCOPE_ENFORCE to "raise", which is only honest when
    nothing is silently delegating — so PENDING being empty IS the gate, not
    a progress note. The two families that held out (connection runtime /
    sharing, and the web-chat transcript) were both unblocked by looking
    again rather than by a migration: chat_messages.user_id is the signed-in
    email, and org_apps.can_manage already carries the app ownership the
    connection tables lack a column for.

    A regression here means someone parked a method in the debt column
    instead of classifying it. There is no longer a debt column.
    """
    assert set(storage.ScopedStore.SCOPE_PENDING) == set(), sorted(
        storage.ScopedStore.SCOPE_PENDING)


def test_scoped_store_cannot_resume_another_owners_task(two_owner):
    """get_or_create_task RESUMES by (conversation_id, local_task_id) without
    consulting the owner column, so forcing owner_email only fixes the mint
    path. A guessed conversation key must not hand over someone else's
    thread to append to."""
    scoped, mine, theirs = two_owner
    base = scoped._base
    now = int(time.time())
    tn, created = base.get_or_create_task(
        thread_ts="t-alex", session_uuid="s-alex", conversation_id="conv-alex",
        local_task_id="1", user_message="alex thread", now=now,
        owner_email=ALEX)
    assert created

    with pytest.raises(ValueError):
        scoped.get_or_create_task(
            thread_ts="t-alex", session_uuid="s-alex",
            conversation_id="conv-alex", local_task_id="1",
            user_message="let me in", now=now)

    # Our own resume still works.
    mine_tn, _ = scoped.get_or_create_task(
        thread_ts="t-mine", session_uuid="s-mine", conversation_id="conv-mine",
        local_task_id="1", user_message="mine", now=now)
    again, created2 = scoped.get_or_create_task(
        thread_ts="t-mine", session_uuid="s-mine", conversation_id="conv-mine",
        local_task_id="1", user_message="mine again", now=now)
    assert created2 is False and again == mine_tn


# --------------------------------------------------------------------------- #
# Tranche 9: Teams context + connected channels are thread-keyed tenant data.  #
# --------------------------------------------------------------------------- #


def test_teams_ctx_and_channels_are_thread_scoped(two_owner):
    """get_teams_ctx hands back a conversation_id + service_url, which is
    enough to POST into that Teams conversation. Reading another owner's is
    a send capability, not a label."""
    scoped, mine, theirs = two_owner
    base = scoped._base
    now = int(time.time())
    their_thread = base.get_task(theirs)["thread_ts"]
    my_thread = base.get_task(mine)["thread_ts"]

    base.set_teams_ctx(their_thread, "conv-alex", "https://svc.example", now=now)
    base.set_teams_ctx(my_thread, "conv-mine", "https://svc.example", now=now)
    base.connect_channel(their_thread, "teams", {"conversation_id": "conv-alex"},
                         now=now)
    base.connect_channel(my_thread, "teams", {"conversation_id": "conv-mine"},
                         now=now)

    assert scoped.get_teams_ctx(their_thread) is None
    assert scoped.get_teams_ctx(my_thread)["conversation_id"] == "conv-mine"

    assert scoped.list_thread_channels(their_thread) == []
    assert {c["kind"] for c in scoped.list_thread_channels(my_thread)} == {"teams"}

    # Writes against someone else's thread are no-ops, not silent rewrites.
    scoped.set_teams_ctx(their_thread, "conv-hijack", "https://evil.example",
                         now=now)
    assert base.get_teams_ctx(their_thread)["conversation_id"] == "conv-alex"
    assert scoped.disconnect_channel(their_thread, "teams") is False
    assert base.list_thread_channels(their_thread)

    # An unknown thread fails closed rather than inheriting an owner.
    assert scoped.get_teams_ctx("no-such-thread") is None
    assert scoped.list_thread_channels("") == []

    assert scoped.latest_teams_draft_channel(theirs) is None


def test_teams_infrastructure_reads_are_not_tenant_data():
    """Two Teams methods are deliberately NOT overrides, and the reason
    differs for each — pin both so a later pass does not "fix" them."""
    # Tenant/region-constant Bot Framework endpoint, no owner dimension.
    assert "any_teams_service_url" in storage.ScopedStore.SCOPE_SAFE
    # The trash-reaction reconciler's restart sweep over every connected
    # channel: a background scan across all owners, and its rows carry no
    # thread_ts to scope on anyway.
    assert "list_teams_ctx" in storage.ScopedStore.SCOPE_SYSTEM_ONLY


# --------------------------------------------------------------------------- #
# Tranche 10: pending approvals carry their task, and the confirm route binds  #
# the action to it.                                                            #
# --------------------------------------------------------------------------- #


def test_pending_approval_is_task_scoped(two_owner):
    scoped, mine, theirs = two_owner
    base = scoped._base
    now = int(time.time())

    base.create_pending_approval(
        request_id="pa-alex", channel_id="conv", thread_ts="t",
        requester_id=ALEX, owner_id=ALEX, request_text="post it",
        held_reply="alex's held reply", now=now, surface="teams",
        task_number=theirs)
    base.create_pending_approval(
        request_id="pa-mine", channel_id="conv", thread_ts="t",
        requester_id=OTHER, owner_id=OTHER, request_text="post it",
        held_reply="my held reply", now=now, surface="teams",
        task_number=mine)
    # Slack-born: no task behind it at all.
    base.create_pending_approval(
        request_id="pa-slack", channel_id="C1", thread_ts="1.0",
        requester_id="U123", owner_id="U456", request_text="x",
        held_reply="slack held reply", now=now)

    assert scoped.get_pending_approval("pa-alex") is None
    assert scoped.get_pending_approval("pa-slack") is None
    assert scoped.get_pending_approval("pa-mine")["held_reply"] == "my held reply"

    # Approving releases a held reply into a Teams group — a send.
    assert scoped.resolve_pending_approval("pa-alex", "approved", "card", now) is False
    assert base.get_pending_approval("pa-alex")["status"] == "pending"
    assert scoped.resolve_pending_approval("pa-slack", "approved", "card", now) is False
    assert base.get_pending_approval("pa-slack")["status"] == "pending"

    assert scoped.resolve_pending_approval("pa-mine", "approved", "card", now) is True
    assert base.get_pending_approval("pa-mine")["status"] == "approved"


def test_confirm_route_binds_action_id_to_its_task():
    """The confirm endpoint access-gates the TASK but took action_id straight
    from the URL, so a user could confirm a held Teams post parked on another
    thread by pairing its id with a task of their own. Pin the binding in the
    source — the route itself needs a live app to exercise."""
    src = (ROOT / "neo" / "web" / "routes" / "tasks.py").read_text()
    body = src[src.index("def _confirm_task_action("):]
    body = body[:body.index("\ndef ")]
    assert '_pa.get("task_number") == task_number' in body, (
        "confirm route must bind the pending approval to this task")


def test_no_shadowed_store_methods():
    """No class in storage.py may define the same member twice.

    class Store used to define the whole pending_approvals block TWICE, and
    Python's last-binding-wins rule decided which copy ran. That cost a test
    cycle, when a tranche-10 edit to create_pending_approval
    landed in the first (dead) copy and had no effect at all. Worse, the two
    copies were not actually identical: the dead one predated task_number, so
    whichever copy won changed the schema the writes used.

    The dead copy was deleted. This test now holds the line at
    zero — a shadowed member is never a style nit here, it is a silently
    ignored edit.
    """
    import ast
    import collections

    tree = ast.parse((ROOT / "neo" / "core" / "storage.py").read_text())
    for cls in (n for n in tree.body if isinstance(n, ast.ClassDef)):
        names = []
        for item in cls.body:
            if isinstance(item, (ast.FunctionDef, ast.AsyncFunctionDef)):
                names.append(item.name)
            elif isinstance(item, ast.Assign):
                names += [t.id for t in item.targets if isinstance(t, ast.Name)]
        dupes = sorted(k for k, v in collections.Counter(names).items() if v > 1)
        assert not dupes, f"{cls.name} defines these twice: {dupes}"


def test_pending_approvals_task_number_migration(tmp_path):
    """Every test DB here is built from CREATE TABLE, which already has the
    column — so the ALTER path that real databases actually take was
    uncovered. Exercise it against a pre-migration schema: the legacy rows
    must survive with a NULL task_number (which is what keeps them
    system-context only), and new rows must carry their task."""
    import sqlite3

    db = tmp_path / "legacy.db"
    con = sqlite3.connect(db)
    con.executescript("""
        CREATE TABLE pending_approvals (
            request_id TEXT PRIMARY KEY, channel_id TEXT NOT NULL,
            thread_ts TEXT NOT NULL, requester_id TEXT NOT NULL,
            owner_id TEXT NOT NULL, request_text TEXT,
            held_reply TEXT NOT NULL,
            status TEXT NOT NULL DEFAULT 'pending',
            created_at INTEGER NOT NULL, resolved_at INTEGER,
            resolved_by TEXT);
        INSERT INTO pending_approvals VALUES
            ('legacy','C','1.0','U1','U2','t','held','pending',1,NULL,NULL);
    """)
    con.commit()
    con.close()

    st = storage.Store.system(db, reason="migration test")
    legacy = st.get_pending_approval("legacy")
    assert legacy["request_id"] == "legacy"
    assert legacy["task_number"] is None

    st.create_pending_approval(
        request_id="new", channel_id="C", thread_ts="1",
        requester_id=ALEX, owner_id=ALEX, request_text="x",
        held_reply="y", now=1, task_number=42)
    assert st.get_pending_approval("new")["task_number"] == 42

    # A NULL task_number is invisible through a scoped view, by design.
    assert st.for_owner(ALEX).get_pending_approval("legacy") is None



# --------------------------------------------------------------------------- #
# Tranche 11: the web-chat transcript (chat_messages).                        #
# --------------------------------------------------------------------------- #


@pytest.fixture()
def two_owner_chat(tmp_path, monkeypatch):
    monkeypatch.setenv("ECHO_PRIMARY_USER", ALEX)
    monkeypatch.setenv("ECHO_SCOPE_ENFORCE", "warn")
    st = storage.Store(tmp_path / "state.db")
    now = int(time.time())
    ids = {}
    for who, tag in ((OTHER, "mine"), (ALEX, "alex")):
        for i, role in enumerate(("user", "assistant")):
            mid = f"{tag}-{i}"
            st.add_chat_message(
                message_id=mid, thread_ts=f"vulcan-chat-{tag}", user_id=who,
                role=role, text=f"{tag} {role} body", now=now,
            )
            ids[f"{tag}_{role}"] = mid
    return st, st.for_owner(OTHER), ids


def test_no_cross_owner_chat_transcript(two_owner_chat):
    """chat_messages.user_id is the SIGNED-IN EMAIL (the column comment says
    so), which is why this family was never really blocked on an identity
    mapping. Three of the four methods already take the owner as an argument;
    update_chat_message takes only a message id, and that one was a real hole
    — the same shape as the message-id writers closed in tranche 7."""
    st, scoped, ids = two_owner_chat
    now = int(time.time())

    # --- reads: naming somebody else returns nothing, not their transcript.
    assert scoped.list_chat_messages(
        thread_ts="vulcan-chat-alex", user_id=ALEX) == []
    # ...and a guessed conversation id under our OWN name is still empty,
    # because the base query pairs thread_ts with user_id.
    assert scoped.list_chat_messages(
        thread_ts="vulcan-chat-alex", user_id=OTHER) == []
    mine = scoped.list_chat_messages(
        thread_ts="vulcan-chat-mine", user_id=OTHER)
    assert [m["id"] for m in mine] == [ids["mine_user"], ids["mine_assistant"]]

    assert scoped.list_chat_conversations(
        user_id=ALEX, prefix="vulcan-chat-") == []
    convos = scoped.list_chat_conversations(
        user_id=OTHER, prefix="vulcan-chat-")
    assert [c["thread_ts"] for c in convos] == ["vulcan-chat-mine"]

    # --- writers: an explicit cross-owner argument raises rather than writing
    #     into somebody else's conversation.
    with pytest.raises(ValueError):
        scoped.add_chat_message(
            message_id="forged", thread_ts="vulcan-chat-alex", user_id=ALEX,
            role="user", text="forged", now=now,
        )
    assert st._chat_message_owner("forged") is None

    # --- the real hole: rewriting a message by id alone.
    scoped.update_chat_message(
        message_id=ids["alex_assistant"], text="HACKED", now=now + 1)
    rows = st.list_chat_messages(thread_ts="vulcan-chat-alex", user_id=ALEX)
    assert [r["text"] for r in rows] == ["alex user body", "alex assistant body"]

    # ...while our own row still updates normally.
    scoped.update_chat_message(
        message_id=ids["mine_assistant"], text="filled in", now=now + 1)
    rows = st.list_chat_messages(thread_ts="vulcan-chat-mine", user_id=OTHER)
    assert rows[1]["text"] == "filled in"

    # An id that does not exist is not ours either (fail closed, no probe).
    assert scoped._owns_chat_message("no-such-id") is False


# --------------------------------------------------------------------------- #
# Tranche 12: per-app connection policy (sharing + default runtime).          #
# --------------------------------------------------------------------------- #


@pytest.fixture()
def two_owner_apps(tmp_path, monkeypatch):
    """Both populations that share the slug-keyed policy tables: an app with
    an org_apps record (owned, default-private) and a platform integration
    with no record at all."""
    monkeypatch.setenv("ECHO_PRIMARY_USER", ALEX)
    monkeypatch.setenv("ECHO_SCOPE_ENFORCE", "warn")
    db = tmp_path / "state.db"
    monkeypatch.setenv("NEO_STATE_DB", str(db))
    st = storage.Store(db)
    org_apps = pytest.importorskip("org_apps")
    for slug, owner in (("alexapp", ALEX), ("myapp", OTHER)):
        org_apps.add_app(
            {"slug": slug, "display_name": slug, "kind": "api_key",
             "identity_mode": "org", "category": "Finance"},
            created_by=owner,
        )
    st.set_connection_sharing("alexapp", "org", set_by=ALEX)
    st.set_connection_runtime("alexapp", "Alexs-MacBook", set_by=ALEX)
    st.set_connection_runtime("ms_graph", "vps", set_by=ALEX)  # no record
    return st, st.for_owner(OTHER), org_apps


def test_no_cross_owner_app_connection_policy(two_owner_apps):
    """The ownership these tables have no column for already exists as a
    function: org_apps.can_manage is what the /integrations routes gate on.
    A slug with no record is a platform integration — deployment config,
    readable — and a slug with a record follows that record."""
    st, scoped, org_apps = two_owner_apps

    # --- another owner's private app: policy reads report the restrictive
    #     default rather than what it is actually set to.
    assert st.get_connection_sharing("alexapp") == "org"
    assert scoped.get_connection_sharing("alexapp") == "personal"
    # the stored runtime is a DEVICE LABEL, so hiding it is not pedantry.
    assert st.get_connection_runtime("alexapp") == "Alexs-MacBook"
    assert scoped.get_connection_runtime("alexapp") == "auto"
    assert "alexapp" not in scoped.all_connection_sharing()
    assert "alexapp" not in scoped.all_connection_runtime()

    # --- a platform integration (no org_apps record) stays visible to all.
    assert scoped.get_connection_runtime("ms_graph") == "vps"
    assert scoped.all_connection_runtime().get("ms_graph") == "vps"

    # --- writes on somebody else's app refuse, and change nothing.
    with pytest.raises(ValueError):
        scoped.set_connection_sharing("alexapp", "personal", set_by=OTHER)
    with pytest.raises(ValueError):
        scoped.set_connection_runtime("alexapp", "vps", set_by=OTHER)
    assert st.get_connection_sharing("alexapp") == "org"
    assert st.get_connection_runtime("alexapp") == "Alexs-MacBook"

    # --- a platform integration has no owner, so a non-super cannot set its
    #     policy either (the route required primary scope for exactly this).
    with pytest.raises(ValueError):
        scoped.set_connection_runtime("ms_graph", "auto", set_by=OTHER)

    # --- our OWN app works, and set_by cannot be spoofed onto someone else.
    scoped.set_connection_sharing("myapp", "org", set_by=ALEX)
    assert scoped.get_connection_sharing("myapp") == "org"
    assert st.get_connection_sharing("myapp") == "org"
    with st._conn() as c:
        who = c.execute(
            "SELECT set_by FROM connection_sharing WHERE slug = 'myapp'"
        ).fetchone()[0]
    assert who == OTHER


# --------------------------------------------------------------------------- #
# Phase 4: the constructor lint.                                              #
#                                                                              #
# Classification only binds code that goes through a ScopedStore. A bare       #
# ``Store(db)`` sidesteps the whole mechanism — it is an unscoped store with   #
# no declared reason, which is exactly the shape this lint must refuse. Phase #
# 1 converted the 35 existing sites to ``Store.system(db, reason=...)``; this  #
# is what stops the 36th from appearing. The point of the rename was never the #
# name, it was having something a test can see.                                #
# --------------------------------------------------------------------------- #

# The repo's own source roots. Anything outside them (web, mac, docs)
# does not open the store.
_SOURCE_ROOTS = ("tools", "neo")
_SKIP_DIRS = {".venv", "node_modules", "__pycache__", ".git", "workspaces"}


def _is_test_path(rel: Path) -> bool:
    return (
        "tests" in rel.parts
        or rel.name.startswith("test_")
        or rel.name == "conftest.py"
    )


def _bare_store_constructions() -> list[str]:
    """Every ``Store(...)`` / ``storage.Store(...)`` call in live source.

    AST, not grep: the two hits in ``shared_prompts.py`` are the text of a
    prompt that TELLS a session how to open the store, and a regex cannot
    tell that from code. ``Store.system(...)`` is a call on an attribute of
    Store, not a construction of it, so it does not match.
    """
    import ast

    found: list[str] = []
    for root in _SOURCE_ROOTS:
        base = ROOT / root
        if not base.is_dir():
            continue
        for path in sorted(base.rglob("*.py")):
            rel = path.relative_to(ROOT)
            if _SKIP_DIRS & set(rel.parts) or _is_test_path(rel):
                continue
            try:
                tree = ast.parse(path.read_text(encoding="utf-8", errors="replace"))
            except SyntaxError:  # pragma: no cover - not our file to fix
                continue
            for node in ast.walk(tree):
                if not isinstance(node, ast.Call):
                    continue
                func = node.func
                name = (
                    func.id if isinstance(func, ast.Name)
                    else func.attr if isinstance(func, ast.Attribute)
                    else None
                )
                if name == "Store":
                    found.append(f"{rel}:{node.lineno}")
    return found


def test_no_bare_store_constructor_in_live_source():
    offenders = _bare_store_constructions()
    assert offenders == [], (
        "bare Store(...) construction(s) found:\n  "
        + "\n  ".join(offenders)
        + "\n\nAn unscoped store must declare itself:\n"
        "  request path  -> store.for_owner(email)  (a ScopedStore)\n"
        "  daemon/poller -> Store.system(db, reason='what runs across owners')"
    )


def test_the_lint_can_actually_see_a_violation(tmp_path, monkeypatch):
    """A lint that passes because it looks nowhere is worse than no lint.

    Points the scanner at a throwaway tree holding one real violation and one
    ``Store.system`` call, and asserts it reports exactly the first.
    """
    pkg = tmp_path / "neo"
    pkg.mkdir()
    (pkg / "offender.py").write_text(
        "from storage import Store\n"
        "s = Store(DB)\n"
        "ok = Store.system(DB, reason='poller')\n"
    )
    monkeypatch.setattr(sys.modules[__name__], "ROOT", tmp_path)
    try:
        found = _bare_store_constructions()
    finally:
        monkeypatch.undo()
    assert found == ["neo/offender.py:2"], found


# --------------------------------------------------------------------------- #
# Violations are RECORDED, not just logged.                       #
#                                                                              #
# Phase 3 is "flip to raise and watch", and the watching half was missing: a   #
# violation existed only as a log line, in a journal the `echo` service user   #
# has no group membership to read, and a raise-mode refusal is invisible       #
# wherever the caller swallows exceptions. Store.reset_redispatch delegated    #
# unscoped ~30 times over 9 days inside a try/except pass before anyone saw    #
# it. These tests pin the recording so that cannot repeat silently.            #
# --------------------------------------------------------------------------- #

def test_warn_mode_records_the_violation_in_the_db(scoped, monkeypatch):
    monkeypatch.setenv("ECHO_SCOPE_ENFORCE", "warn")
    _make_pending(scoped, monkeypatch, "pending_probe_recorded")
    assert scoped.pending_probe_recorded() == "delegated"
    rows = scoped._base.scope_violations()
    assert [r["method"] for r in rows] == ["pending_probe_recorded"]
    row = rows[0]
    assert row["kind"] == "pending" and row["mode"] == "warn"
    assert row["owner_email"] == OTHER
    assert row["hits"] == 1
    assert row["where_from"].endswith(".py:" + row["where_from"].rsplit(":", 1)[1])


def test_raise_mode_records_even_when_the_caller_swallows_it(scoped, monkeypatch):
    """THE failure this exists for: a store call inside try/except pass.

    Raise mode refuses, the caller eats the exception, and under the old
    journal-only telemetry nobody ever learned the call site existed."""
    monkeypatch.setenv("ECHO_SCOPE_ENFORCE", "raise")
    _make_pending(scoped, monkeypatch, "pending_probe_swallowed")
    try:
        scoped.pending_probe_swallowed()
    except Exception:  # noqa: BLE001 - exactly what production did
        pass
    rows = scoped._base.scope_violations()
    assert [r["method"] for r in rows] == ["pending_probe_swallowed"]
    assert rows[0]["mode"] == "raise"


def test_system_only_violation_records_its_own_kind(scoped, monkeypatch):
    monkeypatch.setenv("ECHO_SCOPE_ENFORCE", "raise")
    _make_system_only(scoped, monkeypatch, "system_probe_recorded")
    with pytest.raises(storage.SystemContextRequired):
        scoped.system_probe_recorded()
    assert [r["kind"] for r in scoped._base.scope_violations()] == ["system"]


def test_repeat_hits_do_not_write_a_row_per_call(scoped, monkeypatch):
    """Telemetry must not become a write storm. First hit writes immediately
    (presence is the signal); the rest accumulate until the flush window."""
    monkeypatch.setenv("ECHO_SCOPE_ENFORCE", "warn")
    _make_pending(scoped, monkeypatch, "pending_probe_hot")
    for _ in range(50):
        scoped.pending_probe_hot()
    rows = scoped._base.scope_violations()
    assert len(rows) == 1, "one row per (method, kind, mode, site)"
    assert rows[0]["hits"] == 1, "49 later hits are still inside the window"


def test_flush_window_accumulates_the_missed_hits(scoped, monkeypatch):
    monkeypatch.setenv("ECHO_SCOPE_ENFORCE", "warn")
    _make_pending(scoped, monkeypatch, "pending_probe_flush")
    for _ in range(5):
        scoped.pending_probe_flush()
    # Pretend the flush window has passed, then trip it once more.
    tally = storage.ScopedStore._violation_tally
    for key in list(tally):
        pending, _ = tally[key]
        tally[key] = (pending, 0.0)
    scoped.pending_probe_flush()
    rows = scoped._base.scope_violations()
    assert len(rows) == 1
    assert rows[0]["hits"] == 6, "the 4 throttled hits are not lost, just late"


def test_recording_failure_never_breaks_the_caller(scoped, monkeypatch):
    """A locked/read-only/old database loses the datapoint and NOTHING else."""
    monkeypatch.setenv("ECHO_SCOPE_ENFORCE", "warn")
    _make_pending(scoped, monkeypatch, "pending_probe_nodb")

    def boom(*a, **k):
        raise RuntimeError("db is on fire")

    monkeypatch.setattr(type(scoped._base), "_conn", boom, raising=False)
    assert scoped.pending_probe_nodb() == "delegated"
    monkeypatch.undo()
    assert scoped._base.scope_violations() == []


def test_counter_is_what_healthz_reads(scoped, monkeypatch):
    monkeypatch.setenv("ECHO_SCOPE_ENFORCE", "warn")
    base = scoped._base
    assert base.count_scope_violations() == 0, "0 is the healthy value"
    _make_pending(scoped, monkeypatch, "pending_probe_counted")
    scoped.pending_probe_counted()
    assert base.count_scope_violations() == 1
    assert base.count_scope_violations(since=int(time.time()) + 60) == 0


def test_violation_readers_are_tenant_neutral():
    """They report on the scoping machinery, not on anyone's data, so they
    are SAFE rather than owner-scoped — and must stay audited that way."""
    assert "scope_violations" in storage.ScopedStore.SCOPE_SAFE
    assert "count_scope_violations" in storage.ScopedStore.SCOPE_SAFE


def test_no_cross_owner_reactions(two_owner):
    """Phase 2: the emoji tapback. A reaction row names its reactor by EMAIL,
    so an unscoped read of another owner's message ids discloses who was in
    that thread."""
    scoped, mine, theirs = two_owner
    st = scoped._base
    now = int(time.time())

    mine_mid = st.list_vulcan_messages(mine)[-1]["id"]
    theirs_mid = st.list_vulcan_messages(theirs)[-1]["id"]
    st.toggle_reaction(message_id=theirs_mid, task_number=theirs,
                       reactor=ALEX, emoji="\U0001f680", now=now)

    # Reads: their message id returns nothing, even when named directly, and
    # the poll's version counter never says their thread changed.
    assert scoped.get_reactions_for_messages([theirs_mid]) == {}
    assert scoped.get_reactions_for_messages(
        [theirs_mid], task_number=theirs) == {}
    assert scoped.reactions_version(theirs) == 0
    assert st.reactions_version(theirs) > 0        # the row really is there

    # Writes: refused into their thread, and never recorded as someone else.
    assert scoped.toggle_reaction(
        message_id=theirs_mid, task_number=theirs,
        reactor=OTHER, emoji="\U0001f440", now=now) == (False, [])
    assert len(st.get_reactions_for_messages([theirs_mid])[theirs_mid]) == 1
    with pytest.raises(ValueError):
        scoped.toggle_reaction(message_id=mine_mid, task_number=mine,
                               reactor=ALEX, emoji="\U0001f440", now=now)

    # Its own thread still works end to end.
    added, rows = scoped.toggle_reaction(
        message_id=mine_mid, task_number=mine,
        reactor=OTHER, emoji="\U0001f44d", now=now)
    assert added and rows[0]["reactors"] == [OTHER]
    assert scoped.reactions_version(mine) > 0
    assert scoped.get_reactions_for_messages([mine_mid, theirs_mid]).keys() == {mine_mid}

    # Per-account emoji habits: writes are self-only, reads never cross.
    st.bump_emoji_usage(ALEX, "\U0001f680", now=now)
    assert scoped.top_emojis(ALEX) == []
    with pytest.raises(ValueError):
        scoped.bump_emoji_usage(ALEX, "\U0001f680", now=now)
    scoped.bump_emoji_usage(OTHER, "\U0001f44d", now=now)
    assert scoped.top_emojis(OTHER) == ["\U0001f44d"]


def test_task_keyed_card_and_head_reads_are_owner_gated(two_owner):
    """newest_vulcan_card, vulcan_message_in_task and recent_human_message_heads
    take a task number and return message text. As owner B they must return
    nothing for owner A's task, and still work for B's own."""
    scoped, mine, theirs = two_owner
    base = scoped._base
    now = int(time.time())
    for tn, body in ((mine, "teammate human line"), (theirs, "alex human line")):
        base.append_vulcan_message(
            task_number=tn, author=ALEX if tn == theirs else OTHER, source="web",
            body=body, now=now,
        )
    their_row = base.list_vulcan_messages(theirs, since_id=0)[-1]
    my_row = base.list_vulcan_messages(mine, since_id=0)[-1]
    assert their_row and my_row

    assert scoped.vulcan_message_in_task(
        theirs, their_row["id"], kinds=[their_row["kind"]]) is None
    assert scoped.vulcan_message_in_task(
        mine, my_row["id"], kinds=[my_row["kind"]])["id"] == my_row["id"]

    heads = scoped.recent_human_message_heads([mine, theirs])
    assert theirs not in heads
    assert heads.get(mine) == ["teammate human line"]
    # The unwrapped base (callers that already scoped the numbers) is unchanged.
    assert theirs in base.recent_human_message_heads([mine, theirs])

    base.append_vulcan_message(
        task_number=theirs, author="assistant", source="web", body="card",
        now=now, kind="draft_card", draft_id="d-secret",
    )
    assert scoped.newest_vulcan_card(theirs, "d-secret", kinds=["draft_card"]) is None
    assert base.newest_vulcan_card(theirs, "d-secret", kinds=["draft_card"]) is not None
