"""Settings → Self-mod: where the gate runs its suites (Lane 13).

Three contracts, in the order getting them wrong would hurt:

 1. The engine's resolver prefers the org setting over ECHO_PROMOTE_SUITES_ON
    and floors at "local" — and an unreadable store falls back to the env
    instead of changing how the gate measures.
 2. The setting round-trips through the API, and `effective` reports the same
    precedence the engine applies, so the pane never shows a guess.
 3. A non-super-admin can neither read nor change it, and junk values are
    refused rather than stored.

Paths are relative to this file: the gate runs the suite in a detached
worktree and must measure the candidate, not the deployed tree. The resolver
test loads the engine BY FILE PATH for the same reason — `import
neo_promote` after the route fixture has run would hand back whichever tree
``_promoter()`` cached in sys.modules.
"""
from __future__ import annotations

import asyncio
import importlib.util
import json
import sys
import types
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[3]
for _p in (str(ROOT), str(ROOT / "tools")):
    if _p not in sys.path:
        sys.path.insert(0, _p)

ALEX = "alex@example.com"
HARP = "person13@example.com"


def _candidate_engine():
    spec = importlib.util.spec_from_file_location(
        "echo_promote_suites_candidate", ROOT / "tools" / "neo_promote.py")
    mod = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(mod)
    return mod


class _Req:
    def __init__(self, email, store=None, body=None):
        self.session = {"user": {"email": email}} if email else {}
        self.app = types.SimpleNamespace(state=types.SimpleNamespace(store=store))
        self._body = body

    async def json(self):
        if self._body is None:
            raise ValueError("no body")
        return self._body


@pytest.fixture()
def store(tmp_path):
    from neo.core import storage
    return storage.Store.system(tmp_path / "state.db",
                                reason="suites_on setting test")


@pytest.fixture()
def route(monkeypatch, tmp_path):
    from neo.web.routes import selfmod as S
    ep = S._promoter()
    monkeypatch.setattr(ep, "_is_super_admin", lambda email: email == ALEX)
    # An empty ledger: last_run must come back None, never a KeyError.
    monkeypatch.setattr(ep, "AUDIT_LOG", str(tmp_path / "ledger.jsonl"),
                        raising=False)
    monkeypatch.setattr(ep, "AUDIT_FALLBACK",
                        str(tmp_path / "ledger-fallback.jsonl"), raising=False)
    return S


# --- 1. the engine's resolver -------------------------------------------------

def test_resolver_prefers_the_setting_over_the_env():
    ep = _candidate_engine()
    assert ep._suites_on_resolved(
        env={"ECHO_PROMOTE_SUITES_ON": "local"},
        get_settings=lambda: {"selfmod_suites_on": "github"}) == "github"
    assert ep._suites_on_resolved(
        env={"ECHO_PROMOTE_SUITES_ON": "github"},
        get_settings=lambda: {"selfmod_suites_on": "local"}) == "local"


def test_resolver_falls_back_env_then_local():
    ep = _candidate_engine()
    # Unset setting -> env.
    assert ep._suites_on_resolved(
        env={"ECHO_PROMOTE_SUITES_ON": "github"},
        get_settings=lambda: {"selfmod_suites_on": ""}) == "github"
    # Nothing anywhere -> local, the floor.
    assert ep._suites_on_resolved(env={}, get_settings=lambda: {}) == "local"
    # A junk stored value is ignored, never trusted into a mode.
    assert ep._suites_on_resolved(
        env={}, get_settings=lambda: {"selfmod_suites_on": "banana"}) == "local"


def test_resolver_survives_an_unreadable_store():
    ep = _candidate_engine()

    def boom():
        raise RuntimeError("db locked")

    assert ep._suites_on_resolved(
        env={"ECHO_PROMOTE_SUITES_ON": "github"}, get_settings=boom) == "github"
    assert ep._suites_on_resolved(env={}, get_settings=boom) == "local"


# --- 2. the API round-trip ----------------------------------------------------

def test_setting_round_trips_and_effective_matches(route, store, monkeypatch):
    S = route
    monkeypatch.setenv("ECHO_PROMOTE_SUITES_ON", "local")

    r = asyncio.run(S.set_suites_settings(
        _Req(ALEX, store, {"suites_on": "github"})))
    body = json.loads(r.body)
    assert body["suites_on"] == "github"
    assert body["effective"] == "github", "the setting beats the env"

    r = S.suites_settings(_Req(ALEX, store))
    body = json.loads(r.body)
    assert body["suites_on"] == "github"
    assert "connected" in body["github"]
    assert isinstance(body["github"]["contexts"], list)
    assert body["github"]["last_run"] is None, "empty ledger -> no last run"

    # Clearing the setting hands control back to the env.
    monkeypatch.setenv("ECHO_PROMOTE_SUITES_ON", "github")
    r = asyncio.run(S.set_suites_settings(_Req(ALEX, store, {"suites_on": ""})))
    body = json.loads(r.body)
    assert body["suites_on"] == ""
    assert body["effective"] == "github", "unset setting follows the env"


def test_last_run_pairs_wait_with_verdict(route, store):
    S = route
    ep = S._promoter()
    Path(ep.AUDIT_LOG).write_text(
        json.dumps({"event": "github_gate_wait", "ts": 1000,
                    "commit": "abc123def456", "branch": "selfmod/x",
                    "contexts": ["neo-gate/web"]}) + "\n"
        + json.dumps({"event": "github_gate_red", "ts": 1392,
                      "commit": "abc123def456",
                      "failed": ["neo/web/tests/test_x.py::test_y"]}) + "\n")
    run = S._github_last_run()
    assert run is not None
    assert run["result"] == "red"
    assert run["duration_secs"] == 392
    assert run["branch"] == "selfmod/x"
    assert run["failed"] == ["neo/web/tests/test_x.py::test_y"]


# --- 3. the gate --------------------------------------------------------------

def test_non_super_admin_cannot_read_or_change(route, store):
    S = route
    r = S.suites_settings(_Req(HARP, store))
    assert r.status_code == 403
    r = asyncio.run(S.set_suites_settings(
        _Req(HARP, store, {"suites_on": "github"})))
    assert r.status_code == 403
    assert store.get_org_settings()["selfmod_suites_on"] == "", \
        "a refused write must store nothing"


def test_junk_values_are_refused(route, store):
    S = route
    r = asyncio.run(S.set_suites_settings(
        _Req(ALEX, store, {"suites_on": "staging"})))
    assert r.status_code == 400
    assert store.get_org_settings()["selfmod_suites_on"] == ""
    with pytest.raises(ValueError):
        store.set_selfmod_suites_on("banana")
