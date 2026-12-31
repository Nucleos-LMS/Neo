"""Seat token hygiene + sealing at rest.

What went wrong: ``claude setup-token`` wrapped the token onto two lines, the
browser turned the newline into a space, the save path only stripped the
ends, and a token Anthropic rejected (401) was stored and reported as
"connected". The token also sat in plaintext in a 0644 state.db.

These tests pin:
  1. EVERY whitespace/invisible character is removed, wherever it is.
  2. Only ``sk-ant-oat01-…`` is accepted; an API key gets its own message.
  3. One live check on save: 401/403 refuses, network failure/5xx saves
     unverified (fail open), NEO_SEAT_VALIDATE=off skips it, and the
     validator is injectable so nothing here touches the network.
  4. The token never appears in an error message or a log line.
  5. The stored value is ciphertext; prod-shaped plaintext rows migrate,
     idempotently; an undecryptable row is "no seat", never a crash.
  6. A NEW state DB is created 0600; an existing one is never chmod-ed.
"""
from __future__ import annotations

import logging
import os
import sqlite3
import stat
import sys
from pathlib import Path

import pytest


from neo.core import spawn_options  # noqa: E402
from neo.core.storage import Store  # noqa: E402

from neo.core import seat_token as st  # noqa: E402

WHO = "alex@example.com"
GOOD = "sk-ant-oat01-" + "Ab3_-" * 19              # url-safe, 108 chars
assert len(GOOD) == 108


@pytest.fixture()
def creds(tmp_path, monkeypatch):
    """An isolated credentials dir (the vault key is created inside it)."""
    d = tmp_path / "creds"
    d.mkdir()
    monkeypatch.setenv("NEO_CREDS_DIR", str(d))
    return d


@pytest.fixture()
def store(tmp_path, creds):
    st = Store(tmp_path / "state.db")
    st.upsert_user(WHO)   # a known member (unknown requesters are refused)
    return st


def _raw_token(store) -> str:
    with sqlite3.connect(store.db_path) as c:
        return c.execute("SELECT token FROM user_seat_auth WHERE user_email=?",
                         (WHO,)).fetchone()[0]


def _ok(_tok):
    return st.OK


# --------------------------------------------------------------------------- #
# 1-2. cleaning + shape                                                       #
# --------------------------------------------------------------------------- #

@pytest.mark.parametrize("junk", [
    " ", "\t", "\n", "\r\n", " ", "​", "‌", "‍",
    "⁠", "﻿",
])
def test_every_kind_of_whitespace_is_removed_anywhere(junk):
    pasted = junk + GOOD[:80] + junk + GOOD[80:] + junk
    assert st.clean(pasted) == GOOD


def test_the_real_failure_a_space_at_char_80_is_repaired(store):
    """The exact paste from the first install: a wrapped line → one space."""
    store.set_seat_token(WHO, GOOD[:80] + " " + GOOD[80:], validator=_ok)
    assert store.get_seat_token(WHO) == GOOD


def test_an_api_key_is_named_as_an_api_key(store):
    with pytest.raises(st.SeatTokenError) as e:
        store.set_seat_token(WHO, "sk-ant-api03-" + "k" * 90, validator=_ok)
    assert "API key" in str(e.value)
    assert store.seat_status(WHO)["connected"] is False


@pytest.mark.parametrize("bad", [
    "sk-ant-oat-" + "a" * 60,        # old/fake prefix
    "sk-ant-oat01-",                 # prefix only
    "sk-ant-oat01-abc$def",          # a character no token has
    "hello",
    GOOD.replace("sk-ant-oat01-", "sk-ant-oat02-"),
])
def test_anything_not_seat_shaped_is_refused(store, bad):
    with pytest.raises(st.SeatTokenError) as e:
        store.set_seat_token(WHO, bad, validator=_ok)
    assert "sk-ant-oat01-" in str(e.value)
    assert store.seat_status(WHO)["connected"] is False


def test_an_empty_token_is_refused(store):
    with pytest.raises(ValueError):
        store.set_seat_token(WHO, " \n​ ", validator=_ok)


# --------------------------------------------------------------------------- #
# 3. the live check                                                           #
# --------------------------------------------------------------------------- #

class _Post:
    def __init__(self, status=None, exc=None):
        self.status, self.exc, self.calls = status, exc, []

    def __call__(self, url, headers, body, timeout):
        self.calls.append((url, headers, body, timeout))
        if self.exc:
            raise self.exc
        return self.status


@pytest.fixture()
def live(monkeypatch):
    monkeypatch.setenv("NEO_SEAT_VALIDATE", "on")


@pytest.fixture()
def no_model_pins(monkeypatch):
    for v in ("NEO_SEAT_VALIDATE_MODEL", "ECHO_FAST_MODEL", "FAST_BRAIN_MODEL"):
        monkeypatch.delenv(v, raising=False)


def test_the_live_request_is_the_smallest_one_possible(live, no_model_pins):
    post = _Post(200)
    assert st.validate_live(GOOD, post=post) == st.OK
    url, headers, body, timeout = post.calls[0]
    import json
    b = json.loads(body)
    assert url == "https://api.anthropic.com/v1/messages"
    assert headers["Authorization"] == f"Bearer {GOOD}"
    assert headers["anthropic-beta"] == "oauth-2025-04-20"
    assert headers["anthropic-version"] == "2023-06-01"
    assert b["max_tokens"] == 1 and "haiku" in b["model"]
    assert timeout == 8


def _model_sent(**env):
    post = _Post(200)
    st.validate_live(GOOD, post=post)
    import json
    return json.loads(post.calls[0][2])["model"]


def test_the_check_model_comes_from_intelligence(live, no_model_pins, monkeypatch):
    from neo.core import intelligence
    assert _model_sent() == intelligence.FAST_MODEL
    monkeypatch.setenv("NEO_SEAT_VALIDATE_MODEL", "claude-haiku-9")
    assert _model_sent() == "claude-haiku-9"


def test_a_non_claude_fast_model_never_reaches_the_seat_check(live, no_model_pins, monkeypatch):
    from neo.core import intelligence
    monkeypatch.setenv("ECHO_FAST_MODEL", "gpt-5.4-mini")
    assert _model_sent() == intelligence.FAST_MODEL


def test_the_check_never_opens_the_routes_table(live, no_model_pins, monkeypatch):
    from neo.core import intelligence
    monkeypatch.setattr(intelligence, "_routed",
                        lambda p: (_ for _ in ()).throw(AssertionError("routes read")))
    assert _model_sent() == intelligence.FAST_MODEL


@pytest.mark.parametrize("status", [401, 403])
def test_anthropic_rejecting_the_token_refuses_the_save(store, live, monkeypatch, status):
    monkeypatch.setattr(st, "_http_post", _Post(status))
    with pytest.raises(st.SeatTokenError) as e:
        store.set_seat_token(WHO, GOOD)            # the DEFAULT validator
    assert str(e.value) == st.REJECTED_MSG
    assert "claude setup-token" in str(e.value)
    assert store.seat_status(WHO)["connected"] is False


@pytest.mark.parametrize("post", [
    _Post(500), _Post(503), _Post(429), _Post(400),
    _Post(exc=TimeoutError("timed out")), _Post(exc=OSError("unreachable")),
])
def test_no_answer_saves_anyway_and_says_unverified(store, live, monkeypatch, post):
    monkeypatch.setattr(st, "_http_post", post)
    status = store.set_seat_token(WHO, GOOD)
    assert status["connected"] is True
    assert status["verified"] is False
    assert status["verify_note"] == st.UNVERIFIED_MSG
    assert store.get_seat_token(WHO) == GOOD


def test_a_good_token_saves_verified_with_no_note(store, live, monkeypatch):
    monkeypatch.setattr(st, "_http_post", _Post(200))
    status = store.set_seat_token(WHO, GOOD)
    assert status["verified"] is True and status["verify_note"] is None


@pytest.mark.parametrize("v", ["off", "OFF", "0", "false"])
def test_kill_switch_skips_the_network_entirely(store, monkeypatch, v):
    post = _Post(401)
    monkeypatch.setattr(st, "_http_post", post)
    monkeypatch.setenv("NEO_SEAT_VALIDATE", v)
    status = store.set_seat_token(WHO, GOOD)
    assert post.calls == []
    assert status["connected"] is True and status["verify_note"] is None


def test_validator_none_means_the_caller_already_checked(store, live, monkeypatch):
    post = _Post(401)
    monkeypatch.setattr(st, "_http_post", post)
    store.set_seat_token(WHO, GOOD, validator=None)
    assert post.calls == [] and store.get_seat_token(WHO) == GOOD


# --------------------------------------------------------------------------- #
# 4. never echo the token                                                     #
# --------------------------------------------------------------------------- #

def test_the_token_is_never_in_a_message_or_a_log(store, live, monkeypatch, caplog):
    caplog.set_level(logging.DEBUG)
    for post in (_Post(401), _Post(500), _Post(exc=OSError("x"))):
        monkeypatch.setattr(st, "_http_post", post)
        try:
            store.set_seat_token(WHO, GOOD)
        except st.SeatTokenError as e:
            assert GOOD not in str(e) and GOOD[13:] not in str(e)
    for bad in ("sk-ant-api03-" + "k" * 60, "sk-ant-oat01-ab$cd" + "z" * 50):
        with pytest.raises(st.SeatTokenError) as e:
            store.set_seat_token(WHO, bad, validator=_ok)
        assert bad not in str(e.value)
    assert GOOD[13:] not in caplog.text


# --------------------------------------------------------------------------- #
# 5. sealed at rest                                                           #
# --------------------------------------------------------------------------- #

def test_the_stored_value_is_ciphertext(store, creds):
    store.set_seat_token(WHO, GOOD, validator=_ok)
    raw = _raw_token(store)
    assert raw.startswith(st.SEALED_PREFIX)
    assert GOOD not in raw and GOOD[13:] not in raw
    assert store.get_seat_token(WHO) == GOOD
    key = creds / "vault_master.key"
    assert key.exists() and stat.S_IMODE(key.stat().st_mode) == 0o600
    # The seal is NOT the vault UI: it never authorises it.
    assert not (creds / "vault_enabled.flag").exists()


def test_status_never_needs_to_decrypt(store):
    store.set_seat_token(WHO, GOOD, validator=_ok, label="mine")
    s = store.seat_status(WHO)
    assert s["connected"] is True and s["label"] == "mine"
    assert GOOD not in repr(s)


# The exact user_seat_auth schema prod has (CREATE + the last_meter ALTER).
_PROD_SCHEMA = (
    "CREATE TABLE user_seat_auth (user_email TEXT PRIMARY KEY, token TEXT NOT NULL,"
    " label TEXT, added_at INTEGER, exhausted_until INTEGER NOT NULL DEFAULT 0,"
    " last_error TEXT, last_meter TEXT)"
)


def _prod_shaped_db(path: Path) -> list[tuple]:
    rows = [
        (WHO, GOOD, "Alex's seat", 1762000000, 0, None, "seat"),
        ("bo@example.com", "sk-ant-oat01-" + "B" * 95, None, 1762100000,
         1999999999, "rate limited until reset", "api"),
        ("cy@example.com", "sk-ant-oat01-" + "c" * 95, "setup", 1762200000, 0,
         None, None),
    ]
    with sqlite3.connect(path) as c:
        c.execute(_PROD_SCHEMA)
        c.executemany("INSERT INTO user_seat_auth VALUES (?,?,?,?,?,?,?)", rows)
    return rows


def test_prod_shaped_plaintext_rows_migrate_and_survive(tmp_path, creds):
    db = tmp_path / "state.db"
    rows = _prod_shaped_db(db)
    s = Store(db)
    assert s.get_seat_token(WHO) == GOOD
    with sqlite3.connect(db) as c:
        after = c.execute("SELECT * FROM user_seat_auth ORDER BY user_email").fetchall()
    assert len(after) == 3
    for old, new in zip(sorted(rows), after):
        assert new[1].startswith(st.SEALED_PREFIX)            # sealed
        assert old[1] not in new[1]
        assert st.unseal(new[1]) == old[1]                    # same token
        assert new[0] == old[0] and new[2:] == old[2:]        # nothing else moved
    # The parked seat is still parked; status is unchanged.
    assert s.get_seat_token("bo@example.com") is None
    assert s.seat_status("bo@example.com")["exhausted"] is True


def test_migration_is_idempotent(tmp_path, creds):
    db = tmp_path / "state.db"
    _prod_shaped_db(db)
    Store(db).seat_status(WHO)
    with sqlite3.connect(db) as c:
        first = c.execute("SELECT token FROM user_seat_auth ORDER BY 1").fetchall()
    s2 = Store(db)
    s2.seat_status(WHO)
    assert s2._seal_plaintext_seat_tokens(sqlite3.connect(db)) == 0
    with sqlite3.connect(db) as c:
        second = c.execute("SELECT token FROM user_seat_auth ORDER BY 1").fetchall()
    assert first == second


def test_an_undecryptable_seat_is_refused_never_the_org(store, creds, caplog, monkeypatch):
    """Decision B: a seat that is connected and opted in but
    will not decrypt is NOT "no seat" — the org key must not quietly pay for
    a broken seat. The read stays crash-free (None + a redacted log line);
    the ROUTER refuses with seat_unreadable."""
    store.set_seat_token(WHO, GOOD, validator=_ok)
    store.set_user_settings(WHO, {"seat_first": True}, now=1)
    (creds / "vault_master.key").write_bytes(
        __import__("cryptography.fernet", fromlist=["Fernet"]).Fernet.generate_key())
    caplog.set_level(logging.ERROR)
    assert store.get_seat_token(WHO) is None
    assert "could not be decrypted" in caplog.text
    assert GOOD[13:] not in caplog.text
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-ant-api-fake")   # the service's org key
    d = spawn_options.auth_env({"PATH": "/usr/bin"}, WHO, store)
    assert d.meter == spawn_options.REFUSED_METER
    assert d.reason == spawn_options.REFUSE_SEAT_UNREADABLE
    assert not d.env.get("CLAUDE_CODE_OAUTH_TOKEN")
    assert "sk-ant-api-fake" not in repr(d.env)


def test_a_non_seat_value_in_the_seat_slot_is_refused(store, monkeypatch):
    """A seat slot holding something that is not a seat OAuth token (an API
    key pasted in the wrong box, a mangled value) is never installed as the
    seat and never quietly swapped for the org key: seat_unreadable."""
    store.set_seat_token(WHO, GOOD, validator=_ok)
    store.set_user_settings(WHO, {"seat_first": True}, now=1)
    monkeypatch.setattr(store, "get_seat_token", lambda *a, **k: "sk-ant-api03-not-a-seat")
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-ant-api-fake")
    d = spawn_options.auth_env({"PATH": "/usr/bin"}, WHO, store)
    assert d.reason == spawn_options.REFUSE_SEAT_UNREADABLE
    assert "sk-ant-api03-not-a-seat" not in repr(d.env)
    assert "sk-ant-api-fake" not in repr(d.env)


def test_a_corrupt_sealed_value_is_no_seat(store):
    store.set_seat_token(WHO, GOOD, validator=_ok)
    with sqlite3.connect(store.db_path) as c:
        c.execute("UPDATE user_seat_auth SET token=?", (st.SEALED_PREFIX + "garbage",))
    assert store.get_seat_token(WHO) is None


def test_no_usable_key_stores_plaintext_loudly_and_still_works(tmp_path, monkeypatch, caplog):
    """A box with no credentials dir must still be able to save a seat. It
    stores plaintext, logs an ERROR, and the next Store with a key seals it."""
    missing = tmp_path / "no-such-creds"
    monkeypatch.setenv("NEO_CREDS_DIR", str(missing))
    caplog.set_level(logging.ERROR)
    s = Store(tmp_path / "state.db")
    s.set_seat_token(WHO, GOOD, validator=_ok)
    assert s.get_seat_token(WHO) == GOOD
    assert "UNENCRYPTED" in caplog.text
    assert _raw_token(s) == GOOD
    missing.mkdir()
    s2 = Store(tmp_path / "state.db")
    assert s2.get_seat_token(WHO) == GOOD
    assert _raw_token(s2).startswith(st.SEALED_PREFIX)


# --------------------------------------------------------------------------- #
# 6. DB file mode                                                             #
# --------------------------------------------------------------------------- #

def test_a_new_state_db_is_0600(tmp_path, creds):
    old = os.umask(0o022)
    try:
        s = Store(tmp_path / "fresh.db")
        s.set_seat_token(WHO, GOOD, validator=_ok)
    finally:
        os.umask(old)
    assert stat.S_IMODE((tmp_path / "fresh.db").stat().st_mode) == 0o600
    for side in ("fresh.db-wal", "fresh.db-shm"):
        p = tmp_path / side
        if p.exists():
            assert stat.S_IMODE(p.stat().st_mode) & 0o077 == 0


def test_an_existing_db_mode_is_left_alone(tmp_path, creds):
    """Prod's state.db is shared by two service users via ACLs."""
    p = tmp_path / "shared.db"
    sqlite3.connect(p).close()
    os.chmod(p, 0o660)
    Store(p)
    assert stat.S_IMODE(p.stat().st_mode) == 0o660
