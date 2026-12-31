"""Org billing policy (ai_billing_policy) — Neo onboarding, workstream D.

Pins the contract decision that an org which chose ``seat_only`` NEVER bills
an API key: not the org key the wizard stored, not an ANTHROPIC_API_KEY
inherited from the service env, not on a rate-limited seat's failover. A
requester with no usable seat gets a reconnect-seat reply and NO spawn.

``seat_then_api_key`` (the default) must stay byte-for-byte what it was, and
``api_key_only`` never spends a seat.
"""
from __future__ import annotations

import json
import os
import sys
import time
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "neo" / "core"))

from neo.core import org_config as oc  # noqa: E402
from neo.core import spawn_options as so  # noqa: E402
from neo.core.storage import Store  # noqa: E402

WHO = "pat@example.net"
SEAT = "sk-ant-oat01-" + "s" * 40
ENV_KEY = "sk-ant-api03-ENVKEY" + "e" * 20
CARD_KEY = "sk-ant-api03-CARDKEY" + "c" * 20


@pytest.fixture()
def creds(tmp_path, monkeypatch):
    d = tmp_path / "creds"
    d.mkdir()
    monkeypatch.setenv("NEO_CREDS_DIR", str(d))
    return d


@pytest.fixture()
def store(tmp_path, creds, monkeypatch):
    # Tests run inside a Neo turn on the dev box; a plain Store is refused
    # there by design.
    monkeypatch.delenv("NEO_TURN_TOKEN", raising=False)
    # THE org key lives in the SERVICE env: the router reads it there, never
    # from the env a caller hands in (no call-site key choice).
    monkeypatch.setenv("ANTHROPIC_API_KEY", ENV_KEY)
    st = Store(tmp_path / "state.db")
    st.upsert_user(WHO)   # an unknown requester is refused (round-3, B)
    return st


def _policy(store, p):
    oc.set("ai_billing_policy", p, db=store)


def _seat(store, *, opt_in=False):
    store.set_seat_token(WHO, SEAT, label="t")
    if opt_in:
        store.set_user_settings(WHO, {"seat_first": True}, now=int(time.time()))


def _env(**extra):
    return {"ANTHROPIC_API_KEY": ENV_KEY, "PATH": "/usr/bin", **extra}


def _no_key_anywhere(env):
    blob = json.dumps(env)
    assert ENV_KEY not in blob and CARD_KEY not in blob
    for name in so._KEY_ENV_NAMES:
        # Present-but-blank: the SDK merges os.environ back UNDER options.env,
        # so a popped name would come straight back from the service env.
        assert name in env and env[name] == ""


# ------------------------------------------------------------------ default

def test_default_policy_is_the_legacy_one(store):
    assert so.billing_policy(store) == "seat_then_api_key"
    env, meter = so.auth_env(_env(), WHO, store)
    assert meter == so.API_METER and env["ANTHROPIC_API_KEY"] == ENV_KEY
    assert so.billing_block(WHO, store) is None


def test_unreadable_policy_reads_as_default():
    class Broken:
        def __getattr__(self, name):
            raise RuntimeError("db gone")
    assert so.billing_policy(Broken()) == "seat_then_api_key"
    assert so.billing_block(WHO, Broken()) is None


# ---------------------------------------------------------------- seat_only

def test_seat_only_with_no_seat_has_no_credential_at_all(store, creds):
    _policy(store, "seat_only")
    (creds / "anthropic_api_key.json").write_text(json.dumps({"api_key": CARD_KEY}))
    env, meter = so.auth_env(_env(CLAUDE_CODE_OAUTH_TOKEN="sk-ant-oat01-parent"),
                             WHO, store)
    assert meter == so.SEAT_REQUIRED_METER
    _no_key_anywhere(env)
    assert env["CLAUDE_CODE_OAUTH_TOKEN"] == ""   # not even the parent's seat


def test_seat_only_uses_the_seat_without_opt_in(store):
    _policy(store, "seat_only")
    _seat(store, opt_in=False)        # the org mandated it; seat_first implied
    env, meter = so.auth_env(_env(), WHO, store)
    assert meter == so.SEAT_METER
    assert env["CLAUDE_CODE_OAUTH_TOKEN"] == SEAT
    _no_key_anywhere(env)
    assert so.billing_block(WHO, store) is None


def test_seat_only_blocks_and_explains_a_missing_seat(store):
    _policy(store, "seat_only")
    b = so.billing_block(WHO, store)
    assert b["state"] == "seat_required" and b["reason"] == "no_seat"
    assert "/app/settings/seat" in b["message"]
    assert SEAT not in json.dumps(b)


def test_seat_only_parked_seat_blocks_with_reset_time_no_failover(store):
    _policy(store, "seat_only")
    _seat(store, opt_in=True)
    until = int(time.time()) + 3600
    store.mark_seat_exhausted(WHO, until, "rate limited")
    b = so.billing_block(WHO, store)
    assert b["reason"] == "parked" and b["resets_at"] == until
    assert SEAT not in json.dumps(b)
    env, meter = so.auth_env(_env(), WHO, store)
    assert meter == so.SEAT_REQUIRED_METER
    _no_key_anywhere(env)


def test_seat_only_no_requester_never_bills_the_key(store):
    _policy(store, "seat_only")
    d = so.auth_env(_env(), None, store)
    # Unknown principal is refused before any policy is consulted.
    assert d.meter == so.REFUSED_METER and d.reason == so.REFUSE_UNKNOWN_PRINCIPAL
    _no_key_anywhere(d.env)
    # A named system job has no seat, so seat_only refuses it too.
    d = so.auth_env(_env(), None, store, system_job="triage")
    assert d.meter == so.SEAT_REQUIRED_METER
    _no_key_anywhere(d.env)
    assert so.billing_block(None, store) is not None


def test_seat_only_one_persons_seat_does_not_pay_for_another(store):
    _policy(store, "seat_only")
    _seat(store, opt_in=True)
    store.upsert_user("other@example.net")
    env, meter = so.auth_env(_env(), "other@example.net", store)
    assert meter == so.SEAT_REQUIRED_METER and SEAT not in json.dumps(env)


def test_sdk_env_merge_cannot_restore_the_key(store, monkeypatch):
    """The SDK child env is {**os.environ, **options.env}. With the service
    env carrying a key, the merged result must still carry none."""
    _policy(store, "seat_only")
    monkeypatch.setenv("ANTHROPIC_API_KEY", ENV_KEY)
    with pytest.raises(so.Unauthorized):      # no seat = no options at all
        so.sdk_env(WHO, store)
    merged = {**os.environ, **so.auth_env({}, WHO, store).env}
    assert merged["ANTHROPIC_API_KEY"] == ""


# ------------------------------------------------------------- api_key_only

def test_api_key_only_never_spends_an_opted_in_seat(store):
    _policy(store, "api_key_only")
    _seat(store, opt_in=True)
    env, meter = so.auth_env(_env(CLAUDE_CODE_OAUTH_TOKEN="sk-ant-oat01-parent"),
                             WHO, store)
    assert meter == so.API_METER
    assert env["ANTHROPIC_API_KEY"] == ENV_KEY
    assert env["CLAUDE_CODE_OAUTH_TOKEN"] == "" and SEAT not in json.dumps(env)
    assert so.billing_block(WHO, store) is None


# ------------------------------------------------------- the stored org key

def test_card_key_fills_an_env_with_no_key(store, creds, monkeypatch):
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    (creds / "anthropic_api_key.json").write_text(json.dumps({"api_key": CARD_KEY}))
    env, meter = so.auth_env({"PATH": "/usr/bin"}, WHO, store)
    assert meter == so.API_METER and env["ANTHROPIC_API_KEY"] == CARD_KEY


def test_env_key_outranks_the_card_key(store, creds):
    (creds / "anthropic_api_key.json").write_text(json.dumps({"api_key": CARD_KEY}))
    env, _ = so.auth_env(_env(), WHO, store)
    assert env["ANTHROPIC_API_KEY"] == ENV_KEY


def test_a_seat_token_in_the_key_file_is_not_a_key(store, creds, monkeypatch):
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    (creds / "anthropic_api_key.json").write_text(json.dumps({"api_key": SEAT}))
    d = so.auth_env({"PATH": "/usr/bin"}, WHO, store)
    # No usable org key = REFUSED (never a launch on the box's login file).
    assert d.meter == so.REFUSED_METER and d.reason == so.REFUSE_NO_ORG_KEY
    assert d.env["ANTHROPIC_API_KEY"] == "" and SEAT not in json.dumps(d.env)


# ------------------------------------------------------- the runner choke point

def test_runner_parks_the_turn_without_spawning(store, monkeypatch, tmp_path):
    from neo.core import runner
    _policy(store, "seat_only")
    spawned = []
    monkeypatch.setattr(runner, "_run_dispatch",
                        lambda **kw: spawned.append(kw) or runner.RunResult())
    monkeypatch.setattr(runner, "ensure_brain_auth", lambda: None)
    monkeypatch.setattr(runner, "_install_self_mod_guard",
                        lambda *a, **k: (False, None))
    res = runner.run("hello", tmp_path, store=store, requester_email=WHO)
    assert spawned == []
    assert res.meter == "seat_required" and res.error is None
    assert "/app/settings/seat" in res.final_text


def test_runner_rate_limited_seat_is_not_retried_on_the_key(store, monkeypatch, tmp_path):
    from neo.core import runner
    _policy(store, "seat_only")
    _seat(store)
    calls = []

    def fake_dispatch(**kw):
        calls.append(kw)
        return runner.RunResult(error="Claude usage limit reached", meter=so.SEAT_METER)
    monkeypatch.setattr(runner, "_run_dispatch", fake_dispatch)
    monkeypatch.setattr(runner, "ensure_brain_auth", lambda: None)
    monkeypatch.setattr(runner, "_install_self_mod_guard",
                        lambda *a, **k: (False, None))
    res = runner.run("hello", tmp_path, store=store, requester_email=WHO)
    assert len(calls) == 1                       # no second, key-billed run
    assert res.meter == "seat_required"
    assert "usage limit" in res.final_text


def test_runner_default_policy_still_fails_over_to_the_key(store, monkeypatch, tmp_path):
    from neo.core import runner
    _seat(store, opt_in=True)
    calls = []

    def fake_dispatch(**kw):
        calls.append(kw)
        if len(calls) == 1:
            return runner.RunResult(error="Claude usage limit reached",
                                    meter=so.SEAT_METER)
        return runner.RunResult(final_text="ok", meter=so.API_METER)
    monkeypatch.setattr(runner, "_run_dispatch", fake_dispatch)
    monkeypatch.setattr(runner, "ensure_brain_auth", lambda: None)
    monkeypatch.setattr(runner, "_install_self_mod_guard",
                        lambda *a, **k: (False, None))
    res = runner.run("hello", tmp_path, store=store, requester_email=WHO)
    assert len(calls) == 2 and res.final_text == "ok"
