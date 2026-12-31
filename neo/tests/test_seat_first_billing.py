"""Seat-first billing: route a turn to the requester's OWN Anthropic seat
before the org API key.

Neo bills the org API key for every turn. A Claude seat already buys an
included allowance that sits idle while we pay per token for the same work.
Alex: "every user is connecting their Claude account ... and runs their
personal workload through the Claude seat first, and then only jumps to api
as needed."

These tests pin the four things that would otherwise cost real money or real
turns:

  1. OFF BY DEFAULT, OPT-IN PER PERSON. A seat is licensed to a human. The
     flag alone does nothing, the token alone does nothing; it takes both,
     from that person's own settings.
  2. FAIL TO THE METER THAT WORKS. Anything wrong with the lookup returns
     the API-key env. A billing optimisation must never stop a turn.
  3. EXHAUSTION IS NOT FAILURE. A rate-limited seat is parked, and the very
     next spawn takes the API key with no flag threaded through five layers
     — the cooldown IS the switch.
  4. THE TOKEN NEVER COMES BACK OUT. seat_status is what a UI may see.
"""
from __future__ import annotations

import sys
import time
from pathlib import Path

import pytest


from neo.core import spawn_options  # noqa: E402
from neo.core.storage import Store  # noqa: E402

WHO = "alex@example.com"


@pytest.fixture(autouse=True)
def _org_key(monkeypatch):
    # The router reads the org key from the SERVICE env (os.environ / .env /
    # card), never from the env a caller passes in.
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-ant-api-fake")


@pytest.fixture()
def store(tmp_path):
    st = Store(tmp_path / "state.db")
    # The router refuses an unknown requester (B): these are
    # org members.
    for who in (WHO, "parker@example.com", "skyler@example.com"):
        st.upsert_user(who)
    return st


def _env():
    return {"ANTHROPIC_API_KEY": "sk-ant-api-fake", "PATH": "/usr/bin"}


# --------------------------------------------------------------------- #
# 1. Opt-in                                                              #
# --------------------------------------------------------------------- #

def test_no_opt_in_means_api_meter(store):
    env, meter = spawn_options.auth_env(_env(), WHO, store)
    assert meter == spawn_options.API_METER
    assert not env.get("CLAUDE_CODE_OAUTH_TOKEN")
    assert env["ANTHROPIC_API_KEY"] == "sk-ant-api-fake"


def test_token_without_the_flag_does_nothing(store):
    """Storing a seat is not the same as volunteering it."""
    store.set_seat_token(WHO, "sk-ant-oat01-fake-token-value")
    env, meter = spawn_options.auth_env(_env(), WHO, store)
    assert meter == spawn_options.API_METER
    assert not env.get("CLAUDE_CODE_OAUTH_TOKEN")


def test_flag_without_a_token_does_nothing(store):
    store.set_user_settings(WHO, {"seat_first": True}, now=int(time.time()))
    env, meter = spawn_options.auth_env(_env(), WHO, store)
    assert meter == spawn_options.API_METER


def test_both_together_bill_the_seat(store):
    store.set_seat_token(WHO, "sk-ant-oat01-fake-token-value")
    store.set_user_settings(WHO, {"seat_first": True}, now=int(time.time()))
    env, meter = spawn_options.auth_env(_env(), WHO, store)
    assert meter == spawn_options.SEAT_METER
    assert env["CLAUDE_CODE_OAUTH_TOKEN"] == "sk-ant-oat01-fake-token-value"
    # The org key is WITHHELD, not merely outranked: leaving it set would let
    # a silent fallback happen inside the CLI, and the measurement — which is
    # the entire point of the experiment — would be meaningless.
    #
    # "Withheld" means EMPTY, not ABSENT — see the merge test below. Asserting
    # absence here is what let the first version ship broken: the assertion
    # passed on the returned dict while the real child process got the key
    # back from its parent.
    assert not env.get("ANTHROPIC_API_KEY")


def _sdk_child_env(parent: dict, options_env: dict) -> dict:
    """Reproduce how claude_agent_sdk actually builds the child environment.

    ``subprocess_cli`` does ``{**os.environ, ..., **options.env}``: it
    inherits the WHOLE parent environment and merges ours on top. Any test
    that checks only the dict we return is testing the wrong object.
    """
    return {**parent, "CLAUDE_CODE_ENTRYPOINT": "sdk-py", **options_env}


def test_the_org_key_is_withheld_through_the_sdk_env_merge(store):
    """The regression. Prod ran the seat path for every web turn and still
    billed the org key, because the parent systemd unit carries
    ANTHROPIC_API_KEY (EnvironmentFile=.env) and the SDK merges our env OVER
    that parent — so deleting the key here handed the child the parent's copy.
    A pop cannot remove a key from the dict it is being merged into.
    """
    store.set_seat_token(WHO, "sk-ant-oat01-fake-token-value")
    store.set_user_settings(WHO, {"seat_first": True}, now=int(time.time()))

    parent = _env()  # the session worker's own os.environ: org key present
    env, meter = spawn_options.auth_env(parent, WHO, store)
    assert meter == spawn_options.SEAT_METER

    child = _sdk_child_env(parent, env)
    assert not child.get("ANTHROPIC_API_KEY"), (
        "the child process can still authenticate with the org key, so the "
        "seat is never billed"
    )
    assert child["CLAUDE_CODE_OAUTH_TOKEN"] == "sk-ant-oat01-fake-token-value"


def test_the_cli_path_still_gets_a_complete_env(store):
    """The subprocess path hands over a COMPLETE environment rather than an
    overlay, so the same empty value must withhold the key there too."""
    store.set_seat_token(WHO, "sk-ant-oat01-fake-token-value")
    store.set_user_settings(WHO, {"seat_first": True}, now=int(time.time()))
    env, _meter = spawn_options.auth_env(_env(), WHO, store)
    assert not env.get("ANTHROPIC_API_KEY")
    assert env["PATH"] == "/usr/bin"  # nothing else was disturbed


def test_one_persons_opt_in_does_not_spend_another_persons_seat(store):
    store.set_seat_token(WHO, "sk-ant-oat01-fake-token-value")
    store.set_user_settings(WHO, {"seat_first": True}, now=int(time.time()))
    _env2, meter = spawn_options.auth_env(_env(), "parker@example.com", store)
    assert meter == spawn_options.API_METER


def test_a_named_system_job_bills_the_org_key(store):
    """System work — a triage sweep, a promote gate — has no person behind
    it, so there is no seat it could legitimately spend. It must NAME itself
    (spawn_options.SYSTEM_JOBS) to be paid for by the org key."""
    store.set_seat_token(WHO, "sk-ant-oat01-fake-token-value")
    store.set_user_settings(WHO, {"seat_first": True}, now=int(time.time()))
    d = spawn_options.auth_env(_env(), None, store, system_job="triage")
    assert d.meter == spawn_options.API_METER
    assert d.reason == spawn_options.REASON_SYSTEM_JOB


def test_no_requester_and_no_job_is_refused(store):
    """Unknown principal is NOT a park: it never authorises the org key."""
    d = spawn_options.auth_env(_env(), None, store)
    assert not d.authorized and d.meter == spawn_options.REFUSED_METER
    assert d.env["ANTHROPIC_API_KEY"] == "" and d.env["CLAUDE_CODE_OAUTH_TOKEN"] == ""


# --------------------------------------------------------------------- #
# 2. A broken lookup REFUSES (an outage is not a park)       #
# --------------------------------------------------------------------- #

def test_a_raising_store_refuses_never_the_api_key():
    class Exploding:
        def get_user(self, email):  # the router checks the requester is a user (4158 r3)
            return {"email": email}

        def seat_status(self, email):  # router seat lookup (4158 r3)
            return {"connected": False, "exhausted_until": 0}

        def get_user_settings(self, _email):
            raise RuntimeError("db on fire")

        def get_seat_token(self, _email):
            raise RuntimeError("db on fire")

    d = spawn_options.auth_env(_env(), WHO, Exploding())
    assert not d.authorized and d.reason == spawn_options.REFUSE_STORE_UNAVAILABLE
    assert d.env["ANTHROPIC_API_KEY"] == ""


def test_an_older_store_without_seat_methods_refuses():
    class Old:
        def get_user(self, email):  # the router checks the requester is a user (4158 r3)
            return {"email": email}

        def seat_status(self, email):  # router seat lookup (4158 r3)
            return {"connected": False, "exhausted_until": 0}

        def get_user_settings(self, _email):
            return {"seat_first": True}

    d = spawn_options.auth_env(_env(), WHO, Old())
    assert not d.authorized and d.reason == spawn_options.REFUSE_STORE_UNAVAILABLE


def test_no_store_at_all_is_refused_never_the_org(monkeypatch):
    """Decision B: with no store there is no identity check
    and no ledger — store_unavailable, never a silent org-key run."""
    from neo.core import storage as _st
    monkeypatch.setattr(_st, "open_default_store", lambda *a, **k: None)
    d = spawn_options.auth_env(_env(), WHO, None)
    assert not d.authorized and d.reason == spawn_options.REFUSE_STORE_UNAVAILABLE
    assert d.meter == spawn_options.REFUSED_METER


# --------------------------------------------------------------------- #
# 3. Exhaustion                                                          #
# --------------------------------------------------------------------- #

def test_a_parked_seat_withholds_its_token(store):
    store.set_seat_token(WHO, "sk-ant-oat01-fake-token-value")
    store.set_user_settings(WHO, {"seat_first": True}, now=int(time.time()))
    store.mark_seat_exhausted(WHO, int(time.time()) + 3600, "rate limited")
    _e, meter = spawn_options.auth_env(_env(), WHO, store)
    assert meter == spawn_options.API_METER
    assert store.get_seat_token(WHO) is None
    assert store.seat_status(WHO)["exhausted"] is True


def test_the_cooldown_expires_on_its_own(store):
    store.set_seat_token(WHO, "sk-ant-oat01-fake-token-value")
    store.set_user_settings(WHO, {"seat_first": True}, now=int(time.time()))
    store.mark_seat_exhausted(WHO, int(time.time()) - 5, "yesterday's limit")
    _e, meter = spawn_options.auth_env(_env(), WHO, store)
    assert meter == spawn_options.SEAT_METER


def test_a_fresh_token_clears_the_cooldown(store):
    store.set_seat_token(WHO, "sk-ant-oat01-old-token-aaaaaaaaaaaaaaaaaa")
    store.mark_seat_exhausted(WHO, int(time.time()) + 9999, "limited")
    store.set_seat_token(WHO, "sk-ant-oat01-new-token-bbbbbbbbbbbbbbbbbb")
    assert store.seat_status(WHO)["exhausted"] is False


@pytest.mark.parametrize("blob", [
    {"is_error": True, "result": "Claude usage limit reached"},
    {"is_error": True, "result": "rate_limit_error: too many requests"},
    {"subtype": "error", "errors": ["You have exceeded your usage limit"]},
    # The wording the CLI actually returned.
    {"is_error": True, "result": "You've hit your individual spend limit \u00b7 "
     "raise it at https://claude.ai/settings/usage"},
    {"is_error": True, "result": "You've hit your monthly spend limit \u00b7 raise "
     "it \u00b7 your 5-hour limit resets 8:20pm (UTC)"},
])
def test_rate_limit_signals_are_recognised(blob):
    assert spawn_options.looks_rate_limited(blob) is True


@pytest.mark.parametrize("blob", [
    {"is_error": True, "result": "tool call failed: file not found"},
    {"is_error": False, "result": "here is your answer"},
    None,
    {},
])
def test_ordinary_failures_are_not_mistaken_for_exhaustion(blob):
    """Parking a seat on an unrelated error would silently move the whole
    org back onto the API key and the experiment would read as 'the seat
    holds nothing'."""
    assert spawn_options.looks_rate_limited(blob) is False


@pytest.mark.parametrize("duration_ms", [429, 94291, 142903, 1429034])
def test_429_inside_an_ordinary_number_never_parks_a_seat(duration_ms):
    """THE REGRESSION. Nine minutes after the seat was connected,
    a SUCCESSFUL turn parked it for five hours. "429" was a marker substring,
    and 429 lives inside duration_ms, token counts and dollar amounts; the
    guard that was meant to catch that only held while the blob contained
    neither "rate" nor "limit" -- and the turn's own text was ABOUT rate
    limits. A finished answer is not an exhausted allowance."""
    assert spawn_options.looks_rate_limited({
        "subtype": "success", "is_error": False,
        "result": "the seat rate-limit events answer A1 in tokens",
        "duration_ms": duration_ms, "num_turns": 58,
        "usage": {"input_tokens": 12, "cache_read_input_tokens": 4592260},
        "total_cost_usd": 4.429,
    }) is False


def test_a_real_429_on_a_failed_turn_still_parks_the_seat():
    """The narrowing must not cost us the signal it exists to catch."""
    assert spawn_options.looks_rate_limited({
        "is_error": True, "subtype": "error_during_execution",
        "result": 'api error: {"type":"error","status":429}',
    }) is True


def test_a_successful_reply_about_spend_limits_is_not_exhaustion():
    """This very thread explains spend limits to the user; a turn that
    answered must never park the seat it is talking about."""
    assert spawn_options.looks_rate_limited({
        "is_error": False,
        "result": "You've hit your spend limit; the limit resets at 12:20."}) is False


def test_a_runresult_that_merely_mentions_a_limit_is_not_exhaustion():
    """RunResult serializes its whole raw_lines list, so the model's own
    prose lands in the blob we search. Only the turn's verdict decides."""
    class _RunResult:
        error = None
        final_text = "done"
        raw_lines = ["...text about claude usage limit reached in a doc..."]
    assert spawn_options.looks_rate_limited(_RunResult()) is False

    class _Broken(_RunResult):
        error = "Claude usage limit reached|1792054682"
    assert spawn_options.looks_rate_limited(_Broken()) is True


def test_note_turn_meter_parks_the_seat_and_the_next_spawn_switches(store):
    store.set_seat_token(WHO, "sk-ant-oat01-fake-token-value")
    store.set_user_settings(WHO, {"seat_first": True}, now=int(time.time()))
    _e, meter = spawn_options.auth_env(_env(), WHO, store)
    assert meter == spawn_options.SEAT_METER

    parked = spawn_options.note_turn_meter(
        store, requester=WHO, task_number=42, source="runner",
        meter=spawn_options.SEAT_METER,
        result={"is_error": True, "result": "Claude usage limit reached"},
    )
    assert parked is True
    # No flag threaded anywhere: the cooldown itself is the switch.
    _e2, meter2 = spawn_options.auth_env(_env(), WHO, store)
    assert meter2 == spawn_options.API_METER


def test_a_clean_seat_turn_does_not_park_the_seat(store):
    store.set_seat_token(WHO, "sk-ant-oat01-fake-token-value")
    store.set_user_settings(WHO, {"seat_first": True}, now=int(time.time()))
    parked = spawn_options.note_turn_meter(
        store, requester=WHO, task_number=42, source="runner",
        meter=spawn_options.SEAT_METER,
        result={"is_error": False, "result": "done",
                "usage": {"input_tokens": 10, "cache_read_input_tokens": 5}},
    )
    assert parked is False
    _e, meter = spawn_options.auth_env(_env(), WHO, store)
    assert meter == spawn_options.SEAT_METER


def test_an_api_turn_is_never_blamed_on_the_seat(store):
    """A rate limit on the ORG key must not park someone's personal seat."""
    store.set_seat_token(WHO, "sk-ant-oat01-fake-token-value")
    store.set_user_settings(WHO, {"seat_first": True}, now=int(time.time()))
    parked = spawn_options.note_turn_meter(
        store, requester=WHO, task_number=1, source="runner",
        meter=spawn_options.API_METER,
        result={"is_error": True, "result": "Claude usage limit reached"},
    )
    assert parked is False
    assert store.seat_status(WHO)["exhausted"] is False


# --------------------------------------------------------------------- #
# 4. The token never comes back out / the measurement                    #
# --------------------------------------------------------------------- #

def test_seat_status_never_carries_the_token(store):
    store.set_seat_token(WHO, "sk-ant-oat01-super-secret-value")
    status = store.seat_status(WHO)
    assert status["connected"] is True
    assert "sk-ant-oat01-super-secret-value" not in repr(status)
    assert "token" not in status


def test_clear_seat_token_removes_it(store):
    store.set_seat_token(WHO, "sk-ant-oat01-fake-token-value")
    assert store.clear_seat_token(WHO) is True
    assert store.get_seat_token(WHO) is None
    assert store.seat_status(WHO)["connected"] is False


def test_meter_rollup_separates_the_two_meters(store):
    """The readout that answers 'how big is a seat's included tier' — which
    Anthropic publishes in hours and never in tokens, so it can only be
    measured."""
    now = int(time.time())
    store.log_seat_turn(user_email=WHO, task_number=1, source="session",
                        meter="seat", input_tokens=1_000_000, cost_usd=0.0,
                        now=now)
    store.log_seat_turn(user_email=WHO, task_number=2, source="session",
                        meter="seat", input_tokens=2_000_000, cost_usd=0.0,
                        rate_limited=True, now=now)
    store.log_seat_turn(user_email=WHO, task_number=3, source="session",
                        meter="api", input_tokens=500_000, cost_usd=4.25,
                        now=now)
    roll = store.seat_meter_rollup(user_email=WHO, since=now - 60)
    assert roll["by_meter"]["seat"]["input_tokens"] == 3_000_000
    assert roll["by_meter"]["seat"]["turns"] == 2
    assert roll["by_meter"]["api"]["cost_usd"] == pytest.approx(4.25)
    assert len(roll["rate_limit_events"]) == 1
    assert roll["rate_limit_events"][0]["task_number"] == 2


def test_rollup_is_scoped_to_one_person(store):
    now = int(time.time())
    store.log_seat_turn(user_email=WHO, task_number=1, source="session",
                        meter="seat", input_tokens=10, now=now)
    store.log_seat_turn(user_email="parker@example.com", task_number=2,
                        source="session", meter="seat", input_tokens=99,
                        now=now)
    roll = store.seat_meter_rollup(user_email=WHO, since=now - 60)
    assert roll["by_meter"]["seat"]["input_tokens"] == 10


def test_logging_never_raises_on_a_broken_row(store):
    """Accounting runs after a turn was already delivered; it must not be
    able to turn a delivered answer into an error."""
    store.log_seat_turn(user_email=None, task_number=None, source=None,
                        meter="seat", input_tokens=None, cost_usd=None)


# --------------------------------------------------------------------- #
# 6. The meter changing hands is an EVENT, and the person hears about it #
#    once.                                            #
# --------------------------------------------------------------------- #

def test_no_seat_connected_means_no_transition_to_announce(store):
    # Someone who never volunteered a seat has no "moved off" — the absence
    # of a row IS the answer, so the caller needs no special case.
    assert store.note_meter_change(WHO, "api") is None
    assert store.note_meter_change(WHO, "seat") is None


def test_the_first_meter_seen_is_not_a_change(store):
    store.set_seat_token(WHO, "sk-ant-oat01-fake")
    assert store.note_meter_change(WHO, "seat") is None


def test_moving_off_and_back_each_fire_exactly_once(store):
    store.set_seat_token(WHO, "sk-ant-oat01-fake")
    store.note_meter_change(WHO, "seat")          # establish the baseline
    assert store.note_meter_change(WHO, "api") == "seat"
    # Steady state on the new meter says nothing, however many turns run.
    assert store.note_meter_change(WHO, "api") is None
    assert store.note_meter_change(WHO, "api") is None
    assert store.note_meter_change(WHO, "seat") == "api"
    assert store.note_meter_change(WHO, "seat") is None


def test_one_persons_transition_is_not_anothers(store):
    other = "skyler@example.com"
    store.set_seat_token(WHO, "sk-ant-oat01-fake")
    store.set_seat_token(other, "sk-ant-oat01-other")
    store.note_meter_change(WHO, "seat")
    store.note_meter_change(other, "seat")
    assert store.note_meter_change(WHO, "api") == "seat"
    # Alex moving off his seat says nothing about Skyler's.
    assert store.note_meter_change(other, "seat") is None
    assert store.note_meter_change(other, "api") == "seat"


def test_a_parked_seat_announces_the_api_key_not_the_seat(store, monkeypatch):
    """The notice must describe the meter the NEXT turn will use.

    A turn can SUCCEED on the seat and still come back rate-limited, which
    parks it. Reporting "you are on your seat" in that instant would be a
    lie with a five-hour cooldown behind it.
    """
    store.set_seat_token(WHO, "sk-ant-oat01-fake")
    store.note_meter_change(WHO, "seat")
    sent: list[dict] = []
    monkeypatch.setattr(spawn_options, "_announce_meter_change",
                        lambda base, who, meter, prev: sent.append(
                            {"who": who, "meter": meter, "prev": prev}))
    monkeypatch.setattr(spawn_options, "looks_rate_limited", lambda r: True)
    spawn_options.note_turn_meter(store, requester=WHO, task_number=1,
                                  source="test", meter="seat", result={})
    assert sent == [{"who": WHO, "meter": "api", "prev": "seat"}]


def test_a_notification_failure_never_breaks_a_delivered_turn(store, monkeypatch):
    store.set_seat_token(WHO, "sk-ant-oat01-fake")
    store.note_meter_change(WHO, "seat")

    def boom(*a, **kw):
        raise RuntimeError("slack is down")

    monkeypatch.setattr(spawn_options, "_announce_meter_change", boom)
    # The turn already happened; metering must stay silent about its own
    # failures rather than raise into the delivery path.
    spawn_options.note_turn_meter(store, requester=WHO, task_number=1,
                                  source="test", meter="api", result={})


def test_system_work_has_nobody_to_notify(store, monkeypatch):
    sent: list = []
    monkeypatch.setattr(spawn_options, "_announce_meter_change",
                        lambda *a: sent.append(a))
    spawn_options.note_turn_meter(store, requester=None, task_number=None,
                                  source="triage", meter="api", result={})
    assert sent == []


# --------------------------------------------------------------------- #
# 5. The same decision, read as a GATE                #
#                                                                        #
# Autopilot's per-thread "only on my Claude seat" setting asks a question #
# auth_env deliberately does not answer: not "which meter pays this       #
# spawn" but "is there a seat here that will pay LATER". The three states #
# must stay apart — a parked seat comes back on its own in hours, a seat  #
# that was never connected never does, and a thread that cannot tell them #
# apart either stalls forever or spends the key it was told to avoid.     #
# --------------------------------------------------------------------- #

def _opted_in(store):
    store.set_seat_token(WHO, "sk-ant-oat01-fake-token-value")
    store.set_user_settings(WHO, {"seat_first": True}, now=int(time.time()))


def test_gate_state_ready_when_the_seat_is_paying(store):
    _opted_in(store)
    assert spawn_options.seat_gate_state(WHO, store) == (
        spawn_options.SEAT_READY, 0)


def test_gate_state_parked_carries_the_reset_time(store):
    """THE REGRESSION THIS FILE EXISTS TO CATCH. get_seat_token returns None
    for a parked seat on purpose, so a gate that checked the token first
    would call a merely rate-limited seat "not connected" — and autopilot
    would CLEAR its own gate and drive on the org API key at exactly the
    moment the setting was asking it to stop."""
    _opted_in(store)
    until = int(time.time()) + 3600
    store.mark_seat_exhausted(WHO, until, "rate limited")
    assert store.get_seat_token(WHO) is None          # the trap
    state, resets = spawn_options.seat_gate_state(WHO, store)
    assert state == spawn_options.SEAT_PARKED
    assert resets == until


def test_gate_state_unavailable_without_a_seat(store):
    assert spawn_options.seat_gate_state(WHO, store)[0] == (
        spawn_options.SEAT_UNAVAILABLE)


def test_a_connected_seat_nobody_opted_in_is_not_a_meter(store):
    """seat_first off means auth_env bills the org key on every turn, so
    there is nothing for this gate to guard — it is "unavailable", not
    "ready", or the thread would think it was running on an allowance it
    never touches."""
    store.set_seat_token(WHO, "sk-ant-oat01-fake-token-value")
    assert store.seat_status(WHO)["connected"] is True
    assert spawn_options.seat_gate_state(WHO, store)[0] == (
        spawn_options.SEAT_UNAVAILABLE)


def test_the_cooldown_lifts_the_gate_by_itself(store):
    _opted_in(store)
    store.mark_seat_exhausted(WHO, int(time.time()) - 5, "yesterday's limit")
    assert spawn_options.seat_gate_state(WHO, store)[0] == (
        spawn_options.SEAT_READY)


def test_gate_state_agrees_with_the_meter_that_actually_pays(store):
    """The gate and the spawn must never disagree: whenever the gate says
    ready, auth_env bills the seat, and whenever it does not, it bills the
    key. Two readings of one decision that could drift is how a thread ends
    up guarding nothing."""
    for setup in (lambda: None,
                  lambda: store.set_seat_token(WHO, "sk-ant-oat01-fake-token"),
                  lambda: _opted_in(store),
                  lambda: store.mark_seat_exhausted(
                      WHO, int(time.time()) + 600, "limited")):
        setup()
        state, _resets = spawn_options.seat_gate_state(WHO, store)
        _env_out, meter = spawn_options.auth_env(_env(), WHO, store)
        assert (state == spawn_options.SEAT_READY) == (
            meter == spawn_options.SEAT_METER), state


def test_no_requester_or_no_store_is_unavailable_not_ready(store):
    assert spawn_options.seat_gate_state(None, store)[0] == (
        spawn_options.SEAT_UNAVAILABLE)
    assert spawn_options.seat_gate_state(WHO, None)[0] == (
        spawn_options.SEAT_UNAVAILABLE)


def test_an_older_store_without_seat_methods_is_unavailable():
    class Ancient:
        pass
    assert spawn_options.seat_gate_state(WHO, Ancient())[0] == (
        spawn_options.SEAT_UNAVAILABLE)
