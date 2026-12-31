"""Verification code by VOICE CALL (PSTN slice 3).

SMS from the account's numbers is undeliverable to US mobiles (A2P 10DLC,
Twilio 30034, verified), so ``start_verification`` gained a
``channel`` and defaults to "call". Pins: channel selection (explicit >
org setting > env > "call"), ONE shared throttle across channels, the call
seam is the only thing that runs (never the SMS sender, never a real call),
the TwiML reads the digits twice, and the code never reaches a log.

Paths relative to __file__ (the gate runs suites in a detached worktree).
"""
import logging
import re
import sqlite3
import sys
from pathlib import Path

import pytest


from neo.channels.voice import phone_auth, sms_verify  # noqa: E402

CASEY = "staff29@example.com"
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
    monkeypatch.delenv("PHONE_VERIFY_CHANNEL", raising=False)
    conn = sqlite3.connect(str(path))
    conn.execute("CREATE TABLE users (email TEXT PRIMARY KEY, role TEXT)")
    conn.execute("INSERT INTO users VALUES (?, 'member')", (CASEY,))
    conn.commit()
    conn.close()

    calls, texts = [], []

    def bomb(*a, **k):
        raise AssertionError("a test reached a real Twilio sender")

    import neo.core.approvals as approvals
    monkeypatch.setattr(approvals, "send_sms", bomb)
    armers = []
    monkeypatch.setattr(sms_verify, "_place_code_call",
                        lambda n, c, armed_by=None: armers.append(armed_by)
                        or calls.append((n, c)) or True)
    monkeypatch.setattr(sms_verify, "_send_sms",
                        lambda n, b: texts.append((n, b)) or True)
    # org setting unset unless a test says otherwise
    from neo.core import org_config
    monkeypatch.setattr(org_config, "get", lambda k, d=None, **kw: d)
    clock = Clock()
    monkeypatch.setattr(sms_verify, "_now", clock)
    return {"calls": calls, "texts": texts, "clock": clock, "armers": armers}


def test_default_channel_is_call(env):
    r = sms_verify.start_verification(CASEY, NUM, CASEY)
    assert r["channel"] == "call" and r["sent"] is True
    assert len(env["calls"]) == 1 and env["texts"] == []
    assert env["armers"] == [CASEY]  # G4: armed by the session user who asked
    number, code = env["calls"][0]
    assert number == NUM and re.fullmatch(r"\d{6}", code)
    assert sms_verify.check_code(NUM, code, CASEY)["ok"] is True
    assert phone_auth.resolve_caller(NUM) == CASEY


def test_explicit_sms_channel_texts(env):
    r = sms_verify.start_verification(CASEY, NUM, CASEY, channel="sms")
    assert r["channel"] == "sms"
    assert env["calls"] == [] and len(env["texts"]) == 1


def test_bad_channel_refused_before_any_send(env):
    with pytest.raises(ValueError):
        sms_verify.start_verification(CASEY, NUM, CASEY, channel="pigeon")
    assert env["calls"] == [] and env["texts"] == []


def test_env_then_org_setting_choose_default(env, monkeypatch):
    monkeypatch.setenv("PHONE_VERIFY_CHANNEL", "sms")
    assert sms_verify.default_channel() == "sms"
    from neo.core import org_config
    monkeypatch.setattr(org_config, "get",
                        lambda k, d=None, **kw: "call" if k == "phone_verify_channel" else d)
    assert sms_verify.default_channel() == "call"  # org setting beats env
    monkeypatch.setattr(org_config, "get", lambda k, d=None, **kw: "bogus")
    assert sms_verify.default_channel() == "sms"  # junk org value falls through
    monkeypatch.setenv("PHONE_VERIFY_CHANNEL", "bogus")
    assert sms_verify.default_channel() == "call"


def test_org_key_registered():
    from neo.core import org_config
    assert "phone_verify_channel" in org_config.REGISTRY
    assert org_config.coerce("phone_verify_channel", "SMS") == "sms"


def test_throttle_is_shared_across_channels(env):
    sms_verify.start_verification(CASEY, NUM, CASEY, channel="call")
    env["clock"].t += 5
    with pytest.raises(sms_verify.Throttled):
        sms_verify.start_verification(CASEY, NUM, CASEY, channel="sms")
    assert env["texts"] == []
    # daily cap counts both channels together
    for i in range(sms_verify.MAX_SENDS_PER_DAY - 1):
        env["clock"].t += sms_verify.RESEND_MIN_SECS + 1
        sms_verify.start_verification(CASEY, NUM, CASEY,
                                      channel="sms" if i % 2 else "call")
    env["clock"].t += sms_verify.RESEND_MIN_SECS + 1
    with pytest.raises(sms_verify.Throttled):
        sms_verify.start_verification(CASEY, NUM, CASEY, channel="call")
    assert len(env["calls"]) + len(env["texts"]) == sms_verify.MAX_SENDS_PER_DAY


def test_failed_call_is_send_failed_and_leaves_no_code(env, monkeypatch):
    monkeypatch.setattr(sms_verify, "_place_code_call", lambda n, c, **k: False)
    with pytest.raises(sms_verify.SendFailed, match="call"):
        sms_verify.start_verification(CASEY, NUM, CASEY)
    assert sms_verify.pending(NUM) is None


def test_raising_call_never_logs_the_code(env, monkeypatch, caplog):
    seen = {}

    def boom(n, c, **k):
        seen["code"] = c
        raise RuntimeError(f"twilio said no to {c}")

    monkeypatch.setattr(sms_verify, "_place_code_call", boom)
    with caplog.at_level(logging.DEBUG):
        with pytest.raises(sms_verify.SendFailed):
            sms_verify.start_verification(CASEY, NUM, CASEY)
    assert seen["code"] not in caplog.text
    assert all(seen["code"] not in str(r.exc_info) for r in caplog.records)


def test_twiml_reads_digits_slowly_twice_and_only_digits():
    x = sms_verify.code_call_twiml("481920")
    assert x.count("4, 8, 1, 9, 2, 0") == 2
    assert "<Hangup/>" in x and x.startswith("<?xml")
    assert "481920" not in x  # never run together
    y = sms_verify.code_call_twiml("12<Play>3")
    assert "<Play>" not in y and "1, 2, 3" in y


def test_real_call_seam_refuses_under_pytest():
    """The unpatched seam must never ring a phone from a test run."""
    with pytest.raises(RuntimeError):
        sms_verify._place_code_call(NUM, "123456")


def test_code_call_dials_only_through_the_transmit_choke_point(monkeypatch):
    """G4: the Twilio dial lives in neo.core.transmit and refuses an
    unarmed (or machine-armed) call without touching the network."""
    import urllib.request
    from neo.core import transmit

    def no_net(*a, **k):
        raise AssertionError("dialed without a host-armed identity")

    monkeypatch.setattr(urllib.request, "urlopen", no_net)
    kw = dict(to=NUM, twiml=sms_verify.code_call_twiml("123456"),
              account_sid="AC" + "0" * 32, auth_token="t", from_number="+15555550108")
    for bad in (None, "", "echo", "selfdrive-auto"):
        with pytest.raises(transmit.TransmitRefused):
            transmit.transmit_twilio_call(armed_by=bad, **kw)
    seen = {}

    class Resp:
        status = 201
        def __enter__(self): return self
        def __exit__(self, *a): return False

    def fake(req, timeout=None):
        seen["url"], seen["data"] = req.full_url, req.data
        return Resp()

    monkeypatch.setattr(urllib.request, "urlopen", fake)
    assert transmit.transmit_twilio_call(armed_by=CASEY, **kw) is True
    assert seen["url"].endswith("/Calls.json") and b"Twiml=" in seen["data"]
