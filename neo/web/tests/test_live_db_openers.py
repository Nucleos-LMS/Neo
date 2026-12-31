"""The openers that hardcode the DEPLOYED state.db honour a test's own DB
(to the live-DB guard).

The guard (test_live_db_guard.py) makes a stray open of the live database
FAIL. These tests pin the root-cause fixes, so the stray open never happens:

  1. ``live_db_guard.resolve_state_db``: under the guard, an explicit test DB
     is used and the deployed one is refused, never reopened silently;
  2. ``tools/detach.py``: the worker's store is the test's DB under a test run
     of a non-deployed copy, and the deployed copy never takes a store path
     from the env;
  3. ``tools/neo_promote.py`` ``_state_db()``: REPO defaults to the deployed
     tree, so with no NEO_STATE_DB a test is refused, not pointed at prod;
  4. ``tools/selfmod_ship.py`` ``--check``: hands neo_promote the test's DB
     instead of overwriting it with the deployed path;
  5. the conftests: an inherited VULCAN_MULTI_USER (on in every turn and job
     env) is dropped, so no Store the suite opens seeds the fixture primary
     as an owner, and an inherited primary that is not a reserved test
     mailbox is replaced.

A temp dir stands in for the deployed tree. Paths are relative to __file__.
"""
from __future__ import annotations

import importlib.util
import os
import sqlite3
import subprocess
import sys
import types
from pathlib import Path

import pytest

HERE = Path(__file__).resolve()
ROOT = HERE.parents[3]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from neo.core import live_db_guard as g  # noqa: E402


def _load(rel: str, name: str):
    """A tools/ script from THIS tree, by path, under a private name."""
    spec = importlib.util.spec_from_file_location(name, ROOT / rel)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


@pytest.fixture
def live_root(tmp_path, monkeypatch):
    """A temp dir treated as the deployed install (NEO_HOME, and its state
    dir NEO_DATA holds state.db); attempts this test records are dropped afterwards so
    they do not fail the session."""
    root = tmp_path / "deployed"
    root.mkdir(parents=True)
    monkeypatch.setenv("NEO_HOME", str(root))
    monkeypatch.setenv("NEO_DATA", str(root))
    before = len(g.ATTEMPTS)
    roots = g._ARMED["roots"] + (str(root),)
    monkeypatch.setitem(g._ARMED, "roots", roots)
    monkeypatch.setenv(g.ROOTS_ENV, os.pathsep.join(roots))
    yield root
    del g.ATTEMPTS[before:]


@pytest.fixture
def test_db(tmp_path, monkeypatch):
    db = tmp_path / "own" / "state.db"
    db.parent.mkdir()
    monkeypatch.setenv("NEO_STATE_DB", str(db))
    monkeypatch.delenv("NEO_TEST_STATE_DB", raising=False)
    return db


def _no_state_env(monkeypatch):
    for k in g.STATE_ENV:
        monkeypatch.delenv(k, raising=False)


# --- 1. the shared rule ----------------------------------------------------

def test_resolve_uses_the_explicit_test_db_over_the_deployed_default(live_root, test_db):
    default = live_root / "state.db"
    assert g.resolve_state_db(default) == str(test_db)
    assert g.resolve_state_db(default, env_first=False) == str(test_db)


def test_resolve_refuses_the_deployed_db_when_no_test_db_is_named(live_root, monkeypatch):
    _no_state_env(monkeypatch)
    default = live_root / "state.db"
    n = len(g.ATTEMPTS)
    with pytest.raises(g.LiveDatabaseRefused):
        g.resolve_state_db(default)
    with pytest.raises(g.LiveDatabaseRefused):  # honour_env off: still never silent
        g.resolve_state_db(default, honour_env=False)
    assert len(g.ATTEMPTS) == n + 2


def test_resolve_refuses_an_explicit_db_that_is_itself_live(live_root, monkeypatch):
    live = live_root / "state.db"
    monkeypatch.setenv("NEO_STATE_DB", str(live))
    with pytest.raises(g.LiveDatabaseRefused):
        g.resolve_state_db(live_root / "x" / "state.db")


def test_resolve_keeps_a_tests_own_tree_when_not_env_first(live_root, test_db, tmp_path):
    own_tree_db = tmp_path / "tree" / "state.db"
    assert g.resolve_state_db(own_tree_db, env_first=False) == str(own_tree_db)
    assert g.resolve_state_db(own_tree_db) == str(test_db)


def test_resolve_outside_a_test_run_is_unchanged(live_root):
    default = str(live_root / "state.db")
    assert g.resolve_state_db(default, environ={}) == default
    assert g.resolve_state_db(default, environ={"NEO_STATE_DB": "/tmp/a.db"}) == "/tmp/a.db"
    assert g.resolve_state_db(default, environ={"NEO_STATE_DB": "/tmp/a.db"},
                              honour_env=False) == default


# --- 2. tools/detach.py ----------------------------------------------------

@pytest.fixture
def detach(monkeypatch):
    # A test copy is never the deployed one. CI exports NEO_HOME=<checkout>
    # (test.yml), which at import would make this very file DEPLOYED and
    # refuse the test's own store; the live_root fixture sets its own NEO_HOME.
    monkeypatch.delenv("NEO_HOME", raising=False)
    mod = _load("tools/detach.py", "_detach_under_test")
    # _trusted_base pops names from os.environ: register every var for restore.
    for k, v in list(os.environ.items()):
        monkeypatch.setenv(k, v)
    return mod


def test_detach_worker_store_is_the_tests_db_not_the_deployed_one(detach, live_root, test_db):
    store = detach._open_store(live_root)
    assert store is not None
    assert Path(store.db_path) == test_db
    assert not (live_root / "state.db").exists()


def test_detach_trusted_base_keeps_the_test_db_for_a_test_copy(detach, live_root, test_db):
    so = detach._neo("neo.core.spawn_options")
    env = detach._trusted_base(so)
    assert env.get("NEO_STATE_DB") == str(test_db)
    assert os.environ.get("NEO_STATE_DB") == str(test_db)
    store = detach._open_store(live_root)  # the order run_worker uses
    assert store is not None and Path(store.db_path) == test_db


def test_the_deployed_detach_never_takes_a_store_path_from_the_env(detach, live_root,
                                                                   test_db, monkeypatch):
    """env.json is the launcher's: in the deployed copy, the marker does not
    buy a store of the launcher's choosing, and the deployed DB is refused
    under test rather than opened."""
    monkeypatch.setattr(detach, "DEPLOYED", Path(detach.__file__))
    so = detach._neo("neo.core.spawn_options")
    env = detach._trusted_base(so)
    assert "NEO_STATE_DB" not in env
    n = len(g.ATTEMPTS)
    assert detach._open_store(live_root) is None
    assert not (live_root / "state.db").exists()
    assert len(g.ATTEMPTS) > n


def test_detach_outside_a_test_run_still_drops_the_store_env(detach, monkeypatch, test_db):
    monkeypatch.delenv(g.MARKER, raising=False)
    monkeypatch.delenv("PYTEST_CURRENT_TEST", raising=False)
    so = detach._neo("neo.core.spawn_options")
    env = detach._trusted_base(so)
    assert "NEO_STATE_DB" not in env


# --- 3. tools/neo_promote.py -----------------------------------------------

@pytest.fixture
def promote(live_root, monkeypatch):
    mod = _load("tools/neo_promote.py", "_neo_promote_under_test")
    monkeypatch.setattr(mod, "REPO", live_root)  # REPO = the deployed tree
    return mod


def test_promote_state_db_is_the_tests_db(promote, test_db):
    assert promote._state_db() == test_db


def test_promote_refuses_the_deployed_db_when_no_test_db_is_named(promote, live_root,
                                                                  monkeypatch):
    _no_state_env(monkeypatch)
    with pytest.raises(g.LiveDatabaseRefused):
        promote._state_db()
    with pytest.raises(g.LiveDatabaseRefused):
        promote._conn()
    assert not (live_root / "state.db").exists()


# --- 4. tools/selfmod_ship.py --check --------------------------------------

def _shipper(ship, repo, calls):
    def sh(step, cmd, **kw):
        calls.append(kw.get("env") or {})
        return types.SimpleNamespace(returncode=0)
    return types.SimpleNamespace(repo=repo, branch="selfmod/x-2026-12-20",
                                 a=types.SimpleNamespace(task=1), sh=sh)


def test_ship_check_hands_neo_promote_the_tests_db(live_root, test_db):
    ship = _load("tools/selfmod_ship.py", "_selfmod_ship_under_test")
    calls: list = []
    assert ship.Shipper.step_check(_shipper(ship, live_root, calls)) == 0
    assert calls and calls[0]["NEO_STATE_DB"] == str(test_db)


def test_ship_check_refuses_when_only_the_deployed_db_is_available(live_root, monkeypatch):
    ship = _load("tools/selfmod_ship.py", "_selfmod_ship_under_test")
    _no_state_env(monkeypatch)
    calls: list = []
    with pytest.raises(ship.StepFailed) as e:
        ship.Shipper.step_check(_shipper(ship, live_root, calls))
    assert e.value.step == "check" and calls == []


def test_ship_check_outside_a_test_run_targets_the_deployed_db(live_root, monkeypatch, test_db):
    ship = _load("tools/selfmod_ship.py", "_selfmod_ship_under_test")
    monkeypatch.delenv(g.MARKER, raising=False)
    monkeypatch.delenv("PYTEST_CURRENT_TEST", raising=False)
    assert ship.check_state_db(live_root) == live_root / "state.db"


# --- 5. the conftests ------------------------------------------------------

@pytest.mark.skipif(os.environ.get("NEO_LDO_PROBE") != "1", reason="run by the test below")
def test__probe_inherited_env(tmp_path):
    from neo.core.storage import Store
    assert not os.environ.get("VULCAN_MULTI_USER")
    from neo.core.storage import _is_reserved_email
    assert _is_reserved_email(os.environ.get("ECHO_PRIMARY_USER", ""))
    db = tmp_path / "state.db"
    Store.system(db, reason="probe")
    rows = sqlite3.connect(f"file:{db}?mode=ro", uri=True).execute(
        "SELECT COUNT(*) FROM sqlite_master WHERE name = 'users'").fetchone()
    owners = (0,)
    if rows[0]:
        owners = sqlite3.connect(f"file:{db}?mode=ro", uri=True).execute(
            "SELECT COUNT(*) FROM users WHERE is_primary = 1").fetchone()
    assert owners == (0,), "the suite seeded a primary owner from an inherited env"


def test_an_inherited_multi_user_env_does_not_seed_a_fixture_owner():
    env = {k: v for k, v in os.environ.items()
           if k not in ("PYTEST_CURRENT_TEST", "PYTHONPATH") and "AUTORECORD" not in k}
    env.update(NEO_LDO_PROBE="1", VULCAN_MULTI_USER="true",
               ECHO_PRIMARY_USER="not-a-reserved-mailbox")
    env.pop("NEO_PRIMARY_USER", None)
    r = subprocess.run(
        [sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider",
         f"{HERE.name}::test__probe_inherited_env"],
        cwd=str(HERE.parent), env=env, capture_output=True, text=True, timeout=600)
    assert r.returncode == 0, (r.stdout + r.stderr)[-3000:]
    assert "1 passed" in r.stdout


@pytest.mark.parametrize("conftest", [
    "neo/web/tests/conftest.py", "neo/tests/conftest.py",
    "neo/channels/voice/conftest.py",
])
def test_every_conftest_drops_an_inherited_multi_user_flag(conftest):
    src = (ROOT / conftest).read_text()
    assert 'os.environ.pop("VULCAN_MULTI_USER", None)' in src, conftest
