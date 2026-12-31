"""Tests for neo/channels/voice/sms_verify.py (PSTN auth slice 2: SMS proof).

Every test runs against an isolated state DB with ``_send_sms`` monkeypatched
— a real SMS must never leave a test run. The autouse
fixture also replaces the Twilio-facing approvals.send_sms with a bomb so a
seam regression fails loudly instead of texting someone.

Paths are relative to __file__ (the gate runs suites in a detached worktree).
"""
import hashlib
import sqlite3
import sys
from pathlib import Path

import pytest


from neo.channels.voice import phone_auth, sms_verify  # noqa: E402

OWNER = "avery@org7.example"
CASEY = "staff29@example.com"
RILEY = "staff22@example.com"
NUM = "+14135550100"


class Clock:
    def __init__(self, t=1_800_000_000):
        self.t = t

    def __call__(self):
        return self.t


@pytest.fixture()
def env(tmp_path, monkeypatch):
    path = tmp_path / "state.db"
    monkeypatch.setenv("NEO_STATE_DB", str(path))
    conn = sqlite3.connect(str(path))
    conn.execute("CREATE TABLE users (email TEXT PRIMARY KEY, role TEXT)")
    conn.executemany(
        "INSERT INTO users (email, role) VALUES (?, ?)",
        [(OWNER, "super_admin"), (CASEY, "member"), (RILEY, "member")],
    )
    conn.commit()
    conn.close()

    sent = []

    def fake_send(number, body):
        sent.append((number, body))
        return True

    def bomb(*a, **k):
        raise AssertionError("a test reached the real Twilio sender")

    import neo.core.approvals as approvals
    monkeypatch.setattr(approvals, "send_sms", bomb)
    # Slice 2's tests read the code out of the TEXT; slice 3 made "call" the
    # default, so pin "sms" here and make an unpatched call a bomb.
    monkeypatch.setenv("PHONE_VERIFY_CHANNEL", "sms")
    monkeypatch.setattr(sms_verify, "_place_code_call", bomb)
    monkeypatch.setattr(sms_verify, "_send_sms", fake_send)
    clock = Clock()
    monkeypatch.setattr(sms_verify, "_now", clock)
    return {"db": path, "sent": sent, "clock": clock}


def _code(env, idx=-1):
    body = env["sent"][idx][1]
    return "".join(ch for ch in body.split("code is ")[1][:7] if ch.isdigit())


def _row(env, number=NUM):
    conn = sqlite3.connect(str(env["db"]))
    try:
        return conn.execute(
            "SELECT email, code_hash, salt, expires_at, attempts"
            " FROM phone_verify_codes WHERE number=?", (number,)
        ).fetchone()
    finally:
        conn.close()


# ---------------------------------------------------------------- happy path

def test_start_registers_sends_and_verify_succeeds(env):
    r = sms_verify.start_verification(CASEY, "(413) 555-0100", CASEY)
    assert r == {"number": NUM, "verified": False, "sent": True,
                 "expires_in": sms_verify.CODE_TTL_SECS, "channel": "sms"}
    assert env["sent"][0][0] == NUM
    assert phone_auth.list_numbers(CASEY)[0]["verified"] is False
    assert phone_auth.resolve_caller(NUM) is None  # not yet proven

    out = sms_verify.check_code(NUM, _code(env), CASEY)
    assert out == {"ok": True, "number": NUM}
    assert phone_auth.resolve_caller(NUM) == CASEY
    assert _row(env) is None, "a used code is deleted"


def test_code_is_stored_only_as_salted_hash(env):
    sms_verify.start_verification(CASEY, NUM, CASEY)
    code = _code(env)
    email, code_hash, salt, _exp, attempts = _row(env)
    assert len(code) == 6 and code.isdigit()
    assert code_hash != code and code not in code_hash
    assert len(salt) == 32
    assert code_hash == hashlib.sha256(f"{salt}|{NUM}|{code}".encode()).hexdigest()
    # A different salt for the same code gives a different hash (salted).
    assert code_hash != hashlib.sha256(f"{NUM}|{code}".encode()).hexdigest()


def test_two_codes_get_different_salts(env):
    sms_verify.start_verification(CASEY, NUM, CASEY)
    salt1 = _row(env)[2]
    env["clock"].t += sms_verify.RESEND_MIN_SECS
    sms_verify.start_verification(CASEY, NUM, CASEY)
    assert _row(env)[2] != salt1


def test_already_verified_does_not_send(env):
    sms_verify.start_verification(CASEY, NUM, CASEY)
    sms_verify.check_code(NUM, _code(env), CASEY)
    env["clock"].t += 3600
    r = sms_verify.start_verification(CASEY, NUM, CASEY)
    assert r == {"number": NUM, "verified": True, "sent": False, "channel": "sms"}
    assert len(env["sent"]) == 1


# ---------------------------------------------------------------- expiry

def test_expired_code_is_dead(env):
    sms_verify.start_verification(CASEY, NUM, CASEY)
    code = _code(env)
    env["clock"].t += sms_verify.CODE_TTL_SECS
    assert sms_verify.check_code(NUM, code, CASEY)["reason"] == "expired"
    assert _row(env) is None
    assert phone_auth.resolve_caller(NUM) is None
    # and a retry with the right code after expiry still fails
    assert sms_verify.check_code(NUM, code, CASEY)["reason"] == "no_code"


def test_code_valid_just_before_expiry(env):
    sms_verify.start_verification(CASEY, NUM, CASEY)
    env["clock"].t += sms_verify.CODE_TTL_SECS - 1
    assert sms_verify.check_code(NUM, _code(env), CASEY)["ok"] is True


# ---------------------------------------------------------------- attempt cap

def _wrong(code):
    return f"{(int(code) + 1) % 10**6:06d}"


def test_attempt_cap_kills_code(env):
    sms_verify.start_verification(CASEY, NUM, CASEY)
    code = _code(env)
    for i in range(sms_verify.MAX_ATTEMPTS - 1):
        r = sms_verify.check_code(NUM, _wrong(code), CASEY)
        assert r["reason"] == "wrong_code"
        assert r["attempts_left"] == sms_verify.MAX_ATTEMPTS - 1 - i
    r = sms_verify.check_code(NUM, _wrong(code), CASEY)
    assert r["reason"] == "too_many_attempts"
    # The correct code no longer works — the code is dead.
    assert sms_verify.check_code(NUM, code, CASEY)["ok"] is False
    assert phone_auth.resolve_caller(NUM) is None


def test_stored_attempts_at_cap_refuses_even_correct_code(env):
    """Defence in depth: a row already at the cap is dead on read."""
    sms_verify.start_verification(CASEY, NUM, CASEY)
    conn = sqlite3.connect(str(env["db"]))
    conn.execute("UPDATE phone_verify_codes SET attempts=?", (sms_verify.MAX_ATTEMPTS,))
    conn.commit()
    conn.close()
    assert sms_verify.check_code(NUM, _code(env), CASEY)["reason"] == "too_many_attempts"
    assert phone_auth.resolve_caller(NUM) is None


def test_malformed_code_does_not_consume_attempt(env):
    sms_verify.start_verification(CASEY, NUM, CASEY)
    assert sms_verify.check_code(NUM, "12", CASEY)["reason"] == "malformed"
    assert _row(env)[4] == 0
    assert sms_verify.check_code(NUM, " " + _code(env)[:3] + "-" + _code(env)[3:], CASEY)["ok"]


def test_resend_resets_attempts(env):
    sms_verify.start_verification(CASEY, NUM, CASEY)
    sms_verify.check_code(NUM, _wrong(_code(env)), CASEY)
    env["clock"].t += sms_verify.RESEND_MIN_SECS
    sms_verify.start_verification(CASEY, NUM, CASEY)
    assert _row(env)[4] == 0


# ---------------------------------------------------------------- throttle

def test_resend_within_60s_is_throttled(env):
    sms_verify.start_verification(CASEY, NUM, CASEY)
    env["clock"].t += sms_verify.RESEND_MIN_SECS - 1
    with pytest.raises(sms_verify.Throttled) as ei:
        sms_verify.start_verification(CASEY, NUM, CASEY)
    assert ei.value.retry_after == 1
    assert len(env["sent"]) == 1


def test_daily_send_cap(env):
    for _ in range(sms_verify.MAX_SENDS_PER_DAY):
        sms_verify.start_verification(CASEY, NUM, CASEY)
        env["clock"].t += sms_verify.RESEND_MIN_SECS
    with pytest.raises(sms_verify.Throttled):
        sms_verify.start_verification(CASEY, NUM, CASEY)
    assert len(env["sent"]) == sms_verify.MAX_SENDS_PER_DAY
    # rolling window: a day after the first send, one slot opens
    env["clock"].t = 1_800_000_000 + 86400 + 1
    sms_verify.start_verification(CASEY, NUM, CASEY)
    assert len(env["sent"]) == sms_verify.MAX_SENDS_PER_DAY + 1


def test_daily_cap_survives_successful_verification(env):
    """Deleting the code row must not reset the send budget."""
    for _ in range(sms_verify.MAX_SENDS_PER_DAY):
        sms_verify.start_verification(CASEY, NUM, CASEY)
        env["clock"].t += sms_verify.RESEND_MIN_SECS
    phone_auth.unregister(NUM, CASEY)
    with pytest.raises(sms_verify.Throttled):
        sms_verify.start_verification(CASEY, NUM, CASEY)


def test_failed_send_counts_and_leaves_no_code(env, monkeypatch):
    monkeypatch.setattr(sms_verify, "_send_sms", lambda n, b: False)
    with pytest.raises(sms_verify.SendFailed):
        sms_verify.start_verification(CASEY, NUM, CASEY)
    assert _row(env) is None
    with pytest.raises(sms_verify.Throttled):
        sms_verify.start_verification(CASEY, NUM, CASEY)


def test_send_exception_is_send_failed(env, monkeypatch):
    def boom(n, b):
        raise RuntimeError("twilio down")
    monkeypatch.setattr(sms_verify, "_send_sms", boom)
    with pytest.raises(sms_verify.SendFailed):
        sms_verify.start_verification(CASEY, NUM, CASEY)
    assert _row(env) is None


# ---------------------------------------------------------------- ownership

def test_stranger_cannot_check_or_burn_attempts(env):
    sms_verify.start_verification(CASEY, NUM, CASEY)
    with pytest.raises(PermissionError):
        sms_verify.check_code(NUM, _code(env), RILEY)
    with pytest.raises(PermissionError):
        sms_verify.check_code(NUM, _wrong(_code(env)), RILEY)
    assert _row(env)[4] == 0, "a stranger's guess must not consume an attempt"
    assert phone_auth.resolve_caller(NUM) is None


def test_cannot_start_for_another_account_unless_super(env):
    with pytest.raises(PermissionError):
        sms_verify.start_verification(CASEY, NUM, RILEY)
    sms_verify.start_verification(CASEY, NUM, OWNER)  # super admin may
    assert phone_auth.list_numbers(CASEY)[0]["number"] == NUM


def test_verified_number_cannot_be_taken(env):
    sms_verify.start_verification(CASEY, NUM, CASEY)
    sms_verify.check_code(NUM, _code(env), CASEY)
    env["clock"].t += 3600
    with pytest.raises(ValueError):
        sms_verify.start_verification(RILEY, NUM, RILEY)
    assert phone_auth.resolve_caller(NUM) == CASEY


def test_live_unverified_claim_blocks_others(env):
    sms_verify.start_verification(CASEY, NUM, CASEY)
    env["clock"].t += sms_verify.RESEND_MIN_SECS
    with pytest.raises(ValueError):
        sms_verify.start_verification(RILEY, NUM, RILEY)


def test_stale_unverified_claim_is_reclaimed(env):
    """A squatter's unproven registration can't block the phone's holder."""
    phone_auth.register(RILEY, NUM, RILEY)  # unverified, no code
    sms_verify.start_verification(CASEY, NUM, CASEY)
    assert phone_auth.list_numbers(RILEY) == []
    sms_verify.check_code(NUM, _code(env), CASEY)
    assert phone_auth.resolve_caller(NUM) == CASEY


def test_bad_number_rejected_without_send(env):
    with pytest.raises(ValueError):
        sms_verify.start_verification(CASEY, "anonymous", CASEY)
    assert env["sent"] == []


def test_real_sender_is_the_approvals_path(monkeypatch):
    calls = []
    import neo.core.approvals as approvals
    monkeypatch.setattr(approvals, "send_sms", lambda n, b: calls.append((n, b)) or True)
    # call the ORIGINAL seam (env fixture not used here)
    assert sms_verify._send_sms(NUM, "x") is True
    assert calls == [(NUM, "x")]


def test_reclaim_never_touches_a_verified_row(env):
    """The reclaim helper's own guard, independent of start_verification's
    up-front refusal (defence in depth — both must hold)."""
    sms_verify.start_verification(CASEY, NUM, CASEY)
    sms_verify.check_code(NUM, _code(env), CASEY)
    conn = sms_verify._conn()
    try:
        conn.execute("BEGIN IMMEDIATE")
        sms_verify._reclaim_stale_unverified(conn, NUM, RILEY, env["clock"].t + 10**6)
        conn.execute("COMMIT")
    finally:
        conn.close()
    assert phone_auth.resolve_caller(NUM) == CASEY
