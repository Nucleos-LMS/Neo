"""No test run may touch a LIVE database.

A fixture owner (the suites' example.com primary) reached prod's users table
three times, each time with NEO_STATE_DB redirected to a temp file:
code opens the deployed state.db by hardcoded path, and the Store boot seed
did the rest. These tests pin each layer of the guard:

  1. the audit hook refuses a write-capable sqlite open under a protected
     root, records it, and allows a read-only ``mode=ro`` probe;
  2. Store refuses a protected path while the guard marker is set, in this
     process AND in a child that inherited the env;
  3. an inherited NEO_STATE_DB / NEO_TEST_STATE_DB naming a live
     file is replaced;
  4. seed_primary_user never makes a reserved test mailbox the owner of a
     live database;
  5. any recorded attempt fails the pytest session;
  6. every suite's conftest arms the guard.

A temp dir stands in for the live state dir (NEO_DATA / the armed roots),
so nothing here opens a real database. Paths are relative to __file__.
"""
from __future__ import annotations

import os
import sqlite3
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[3]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from neo.core import live_db_guard as g  # noqa: E402
from neo.core import storage  # noqa: E402

RESERVED = "owner@sample.test"


@pytest.fixture
def live_root(tmp_path, monkeypatch):
    """A temp dir treated as the deployed tree, for both the audit hook and
    Store; attempts recorded by the test are removed afterwards so they do
    not fail this very session."""
    root = tmp_path / "deployed"
    root.mkdir(parents=True)
    before = len(g.ATTEMPTS)
    monkeypatch.setenv("NEO_DATA", str(root))
    roots = g._ARMED["roots"] + (str(root),)
    monkeypatch.setitem(g._ARMED, "roots", roots)
    monkeypatch.setenv(g.ROOTS_ENV, os.pathsep.join(roots))  # what children see
    yield root
    del g.ATTEMPTS[before:]


def test_the_guard_is_armed_for_this_suite():
    assert g._ARMED["on"] is True
    assert os.environ.get(g.MARKER) == "1"
    for spelling in g.DEPLOY_SPELLINGS:
        assert spelling in g.protected_roots()


def test_a_write_capable_open_of_a_live_db_is_refused_and_recorded(live_root):
    db = live_root / "state.db"
    n = len(g.ATTEMPTS)
    with pytest.raises(g.LiveDatabaseRefused):
        sqlite3.connect(str(db))
    assert not db.exists()
    assert len(g.ATTEMPTS) == n + 1 and g.ATTEMPTS[-1]["path"] == str(db)
    with pytest.raises(g.LiveDatabaseRefused):  # a rw URI is no way around it
        sqlite3.connect(f"file:{db}?mode=rwc", uri=True)


def test_a_read_only_probe_and_a_temp_db_are_allowed(live_root, tmp_path):
    db = live_root / "state.db"
    n = len(g.ATTEMPTS)
    with pytest.raises(sqlite3.OperationalError):  # missing file, not refused
        sqlite3.connect(f"file:{db}?mode=ro", uri=True).execute("select 1")
    sqlite3.connect(str(tmp_path / "scratch.db")).close()
    sqlite3.connect(":memory:").close()
    assert len(g.ATTEMPTS) == n


def test_store_refuses_a_live_path_even_when_the_caller_swallows_errors(live_root):
    db = live_root / "state.db"
    n = len(g.ATTEMPTS)
    try:
        storage.Store.system(db, reason="test")
    except Exception:  # noqa: BLE001 - the way a careless caller would
        pass
    assert not db.exists()
    assert len(g.ATTEMPTS) > n  # recorded: the session will still fail


def test_a_child_process_inherits_the_refusal(live_root):
    db = live_root / "state.db"
    env = dict(os.environ, PYTHONPATH=str(ROOT), VULCAN_MULTI_USER="true",
               ECHO_PRIMARY_USER=RESERVED)
    env.pop("PYTEST_CURRENT_TEST", None)  # the marker alone must suffice
    code = ("import sys; from pathlib import Path; from neo.core.storage import Store\n"
            f"Store.system(Path({str(db)!r}), reason='child')\n")
    r = subprocess.run([sys.executable, "-c", code], env=env, cwd=str(ROOT),
                       capture_output=True, text=True, timeout=120)
    assert r.returncode != 0, r.stdout + r.stderr
    assert "LiveDatabaseRefused" in r.stderr
    assert not db.exists()


def test_a_tests_own_data_dir_is_not_live(tmp_path, monkeypatch):
    monkeypatch.setenv("NEO_DATA", str(tmp_path))
    assert not g.is_protected(str(tmp_path / "state.db"))
    storage.Store.system(tmp_path / "state.db", reason="test")  # not refused


def test_a_child_of_a_test_with_its_own_data_dir_is_not_refused(tmp_path):
    env = dict(os.environ, PYTHONPATH=str(ROOT), NEO_DATA=str(tmp_path))
    code = ("from pathlib import Path; from neo.core.storage import Store\n"
            f"Store.system(Path({str(tmp_path / 'state.db')!r}), reason='child')\n")
    r = subprocess.run([sys.executable, "-c", code], env=env, cwd=str(ROOT),
                       capture_output=True, text=True, timeout=120)
    assert r.returncode == 0, r.stderr[-2000:]


def test_an_inherited_live_state_db_is_replaced(live_root):
    live = str(live_root / "state.db")
    env = {"NEO_DATA": str(live_root), "NEO_STATE_DB": live,
           "NEO_TEST_STATE_DB": live}
    fixed = g.ensure_safe_env(env)
    assert sorted(fixed) == ["NEO_STATE_DB", "NEO_TEST_STATE_DB"]
    for k in fixed:
        assert env[k] != live and not g.is_protected(env[k], g.protected_roots(env))
    safe = {"NEO_DATA": str(live_root), "NEO_STATE_DB": "/tmp/x/state.db"}
    assert g.ensure_safe_env(safe) == [] and safe["NEO_STATE_DB"] == "/tmp/x/state.db"


def test_a_reserved_mailbox_is_never_seeded_as_a_live_owner(tmp_path, monkeypatch):
    home = tmp_path / "instance"
    s = storage.Store.system(home / "state.db", reason="test")  # not live yet
    roots = g._ARMED["roots"]
    monkeypatch.setitem(g._ARMED, "roots", roots + (str(home),))  # now it is live
    with pytest.raises(ValueError, match="reserved test address"):
        s.seed_primary_user(RESERVED)
    rows = sqlite3.connect(f"file:{home / 'state.db'}?mode=ro", uri=True).execute(
        "SELECT COUNT(*) FROM users WHERE email = ?", (RESERVED,)).fetchone()
    assert rows == (0,)
    monkeypatch.setitem(g._ARMED, "roots", roots)  # a temp test DB seeds as before
    assert s.seed_primary_user(RESERVED)["role"] == "owner"


@pytest.mark.parametrize("email,reserved", [
    ("someone@example.com", True), ("a@mail.example.org", True),
    ("b@example.net", True), ("c@box.test", True), ("d@x.invalid", True),
    ("e@host.localhost", True), ("f@corp.example", True),
    ("not-an-email", False), ("", False), ("trailing@", False),
])
def test_reserved_mailboxes(email, reserved):
    assert storage._is_reserved_email(email) is reserved


def test_any_attempt_fails_the_session():
    class _S:
        exitstatus = 0
    n = len(g.ATTEMPTS)
    s = _S()
    g.pytest_sessionfinish_hook(s)
    assert s.exitstatus == 0 or n  # clean unless something already leaked
    g.ATTEMPTS.append({"path": "/x/state.db", "how": "test", "test": "", "stack": ""})
    try:
        s = _S()
        g.pytest_sessionfinish_hook(s)
        assert s.exitstatus == 1
    finally:
        del g.ATTEMPTS[n:]


@pytest.mark.parametrize("conftest", [
    "neo/web/tests/conftest.py", "neo/tests/conftest.py",
    "neo/channels/voice/conftest.py",
])
def test_every_suite_arms_the_guard_and_fails_on_an_attempt(conftest):
    src = (ROOT / conftest).read_text()
    arm = src.index("_LIVE_DB_GUARD = _arm_live_db_guard(")
    assert "_LIVE_DB_GUARD.pytest_sessionfinish_hook(session)" in src
    # Armed before the conftest settles its state DB.
    first_state = min(i for i in (src.find('os.environ["NEO_STATE_DB"]'),
                                  src.find('os.environ.get("NEO_STATE_DB")'),
                                  src.find('os.environ.get("NEO_TEST_STATE_DB")'))
                      if i >= 0)
    assert arm < first_state, conftest
