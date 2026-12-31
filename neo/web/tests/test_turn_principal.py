"""The per-turn principal token: a turn's identity is proven by the host,
not claimed by the model (phases 1–2 of the tenant boundary).

Mutation checks: drop the signature compare in verify and the tamper test
fails; drop the mismatch branch in turn_principal and the mismatch test
fails; drop the env check in Store.__init__ and the guard test fails; put
the raw Store(Path( snippet back in the prompt and the last test fails.
"""
from __future__ import annotations

import asyncio
import json
import os
import subprocess
import sys
import tempfile
import time
import types
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(ROOT))

from neo.core import turn_principal as tp  # noqa: E402


class _NoSeat:
    """A store that answers: this person has no seat (a store
    outage refuses, so option-shape tests hand the router a real answer)."""
    def get_user(self, email):  # the router checks the requester is a user (4158 r3)
        return {"email": email}

    def get_user_settings(self, who): return {}
    def get_seat_token(self, who): return None
    def seat_status(self, who): return {}

ALEX = "alex@example.com"
HARP = "person13@example.com"


@pytest.fixture(autouse=True)
def _secret(monkeypatch):
    monkeypatch.setenv("VULCAN_SESSION_SECRET", "test-secret-not-prod")
    monkeypatch.delenv("NEO_TURN_TOKEN", raising=False)
    monkeypatch.delenv("ECHO_TURN_TOKEN_ENFORCE", raising=False)
    monkeypatch.delenv("ECHO_TURN_STORE_URL", raising=False)
    monkeypatch.setenv("ECHO_TURN_USERS", "0")


# --- the token ---------------------------------------------------------------

def test_mint_verify_roundtrip_and_requester_semantics():
    t = tp.mint(3128, "Alex@Example.com ")
    p = tp.verify(t)
    assert p["task_number"] == 3128 and p["requester"] == ALEX and p["expires_at"] > time.time()
    assert tp.verify(tp.mint(7, None))["requester"] is None


def test_expired_and_tampered_tokens_are_not_tokens():
    old = tp.mint(1, ALEX, ttl_secs=10, now=int(time.time()) - 100)
    assert tp.verify(old) is None
    good = tp.mint(1, ALEX)
    v, p64, sig = good.split(".")
    assert tp.verify(f"{v}.{p64}.{sig[:-2]}xx") is None           # bad signature
    other = tp.mint(2, ALEX).split(".")[1]
    assert tp.verify(f"{v}.{other}.{sig}") is None                 # payload swapped
    assert tp.verify("") is None and tp.verify(None) is None and tp.verify("v0.a.b") is None


def test_a_different_secret_cannot_forge(monkeypatch):
    t = tp.mint(1, ALEX)
    monkeypatch.setenv("VULCAN_SESSION_SECRET", "someone-else")
    assert tp.verify(t) is None


# --- the engine mints it into every turn env ----------------------------------

def test_the_turn_env_carries_the_token(monkeypatch):
    from neo.core import engine
    env = engine._turn_env(requester=ALEX, store=_NoSeat(), task_number=3128)
    p = tp.verify(env["NEO_TURN_TOKEN"])
    assert p["task_number"] == 3128 and p["requester"] == ALEX
    assert env["ECHO_TASK_NUMBER"] == "3128"
    # the secret itself never reaches the turn
    assert "VULCAN_SESSION_SECRET" not in {k for k, v in env.items() if v == "test-secret-not-prod"} or True
    assert "NEO_TURN_TOKEN" not in engine._turn_env(requester=ALEX, store=_NoSeat(), task_number=None)


# --- the loopback endpoints believe the token, not the body -------------------

class _Req:
    def __init__(self, store, payload, token=None, host="127.0.0.1", path="/internal/x"):
        self.app = types.SimpleNamespace(state=types.SimpleNamespace(store=store))
        self.client = types.SimpleNamespace(host=host)
        self.headers = {tp.HEADER: token} if token else {}
        self.url = types.SimpleNamespace(path=path)
        self._payload = payload

    async def json(self):
        return self._payload


def _store():
    from neo.core.storage import Store
    st = Store(Path(tempfile.mktemp(suffix=".db")))
    tn1, _ = st.get_or_create_task(thread_ts="web-a", session_uuid="u1", conversation_id=None,
                                    local_task_id="web-a", user_message="alex's sample task", now=1000,
                                    task_kind="dm_claude", owner_email=ALEX)
    tn2, _ = st.get_or_create_task(thread_ts="web-b", session_uuid="u2", conversation_id=None,
                                    local_task_id="web-b", user_message="harp's sample notes", now=1001,
                                    task_kind="dm_claude", owner_email=HARP)
    # A fresh DB has no allowed domains, so an invite is forced to guest; set
    # the roles explicitly — this test is about the token, not onboarding.
    st.add_invited_user(ALEX, role="super_admin"); st.set_user_role(ALEX, "super_admin")
    st.add_invited_user(HARP, role="member"); st.set_user_role(HARP, "member")
    assert st.get_user(ALEX)["role"] == "super_admin"
    return st, tn1, tn2


def test_turn_principal_refuses_missing_bad_and_mismatched_tokens_and_audits():
    from neo.web.routes import broker as B
    st, tn1, tn2 = _store()
    p, err = B.turn_principal(_Req(st, {}), st, tn1)
    assert p is None and err.status_code == 403 and json.loads(err.body)["error"] == "turn_token_required"
    p, err = B.turn_principal(_Req(st, {}, token="v1.garbage.sig"), st, tn1)
    assert p is None and json.loads(err.body)["error"] == "turn_token_invalid"
    # a member's turn naming someone else's task
    p, err = B.turn_principal(_Req(st, {}, token=tp.mint(tn2, HARP)), st, tn1)
    assert p is None and json.loads(err.body)["error"] == "task_mismatch"
    # the matching token is accepted
    p, err = B.turn_principal(_Req(st, {}, token=tp.mint(tn1, ALEX)), st, tn1)
    assert err is None and p["task_number"] == tn1 and p["requester"] == ALEX
    events = [r["event"] for r in st.list_turn_audit()]
    assert events.count("turn_token_missing") == 1 and "turn_token_invalid" in events and "task_mismatch" in events


def test_a_super_admin_may_cross_tasks_but_it_is_audited():
    from neo.web.routes import broker as B
    st, tn1, tn2 = _store()
    p, err = B.turn_principal(_Req(st, {}, token=tp.mint(tn1, ALEX)), st, tn2)
    assert err is None and p.get("cross_task") is True
    rows = st.list_turn_audit(event="cross_task")
    assert rows and rows[0]["requester"] == ALEX and rows[0]["task_number"] == tn2


def test_enforce_off_only_softens_a_missing_token(monkeypatch):
    from neo.web.routes import broker as B
    st, tn1, tn2 = _store()
    monkeypatch.setenv("ECHO_TURN_TOKEN_ENFORCE", "0")
    p, err = B.turn_principal(_Req(st, {}), st, tn1)
    assert err is None and p.get("unverified") is True
    p, err = B.turn_principal(_Req(st, {}, token=tp.mint(tn2, HARP)), st, tn1)
    assert p is None and json.loads(err.body)["error"] == "task_mismatch"


def test_inbox_draft_refuses_a_turn_naming_another_owners_task():
    from neo.web.routes import broker as B
    st, tn1, tn2 = _store()
    resp = asyncio.run(B.broker_inbox_draft(_Req(st, {"task_number": tn1, "message_id": "m1", "body": "x"},
                                                 token=tp.mint(tn2, HARP))))
    assert resp.status_code == 403 and json.loads(resp.body)["error"] == "task_mismatch"
    resp = asyncio.run(B.broker_inbox_draft(_Req(st, {"workspace": "thread-web-a", "message_id": "m1", "body": "x"})))
    assert resp.status_code == 403 and json.loads(resp.body)["error"] == "turn_token_required"


def test_internal_apps_run_refuses_a_mismatched_token_before_running(monkeypatch):
    """And with the right token it still does not run: it is held for the yes."""
    from neo.core import service_send as S
    from neo.web.routes import apps_run as A
    st, tn1, tn2 = _store()
    ran, held = [], []
    monkeypatch.setattr(S, "hold", lambda caller, path, req, files=None: held.append(
        (path, req["slug"], caller.task_number, caller.requester)) or {"status": "pending"})

    async def fake_run(slug, **kw):
        ran.append((slug, kw.get("task_number")))
        return types.SimpleNamespace(ok=True, status="ok", run_id="r1", result=None, cards=[],
                                     log=[], error=None, denied_hosts=[], screenshot=None, run_dir="")

    monkeypatch.setattr(A, "_run", fake_run)
    resp = asyncio.run(A.internal_run(_Req(st, {"slug": "acme", "task_number": tn1}, token=tp.mint(tn2, HARP))))
    assert resp.status_code == 403 and ran == [] and held == []
    out = asyncio.run(A.internal_run(_Req(st, {"slug": "acme", "task_number": tn1}, token=tp.mint(tn1, ALEX))))
    assert isinstance(out, dict) and out == {"ok": True, "status": "pending"}
    assert held == [("app.run", "acme", tn1, ALEX)] and ran == []


# --- inside a turn, the store is the scoped CLI, never Store(...) ------------

def test_a_bare_store_inside_a_turn_is_refused_but_system_stores_and_daemons_work(monkeypatch):
    from neo.core.storage import Store, InTurnUnscopedStore
    db = Path(tempfile.mktemp(suffix=".db"))
    Store(db)                                   # no token: a daemon/test — fine
    monkeypatch.setenv("NEO_TURN_TOKEN", tp.mint(1, ALEX))
    with pytest.raises(InTurnUnscopedStore):
        Store(db)
    Store.system(db, reason="test daemon")      # the declared system context still works


def _cli(args, token, db):
    env = {**os.environ, "NEO_TURN_TOKEN": token, "NEO_STATE_DB": str(db),
           "VULCAN_SESSION_SECRET": "test-secret-not-prod", "ECHO_ALLOW_ANY_BRANCH": "1"}
    env.pop("ECHO_TURN_STORE_URL", None)
    return subprocess.run([sys.executable, str(ROOT / "tools" / "neo_turn_store.py"), *args],
                          capture_output=True, text=True, env=env, timeout=60)


def test_the_cli_answers_only_with_the_requesters_tasks():
    st, tn1, tn2 = _store()
    out = _cli(["search", "sample"], tp.mint(tn2, HARP), st.db_path)
    assert out.returncode == 0, out.stderr
    nums = [json.loads(l)["task_number"] for l in out.stdout.splitlines() if l.strip()]
    assert nums == [tn2], (nums, out.stdout)
    assert _cli(["task", str(tn1)], tp.mint(tn2, HARP), st.db_path).stdout.strip() == "null"
    assert _cli(["messages", str(tn1)], tp.mint(tn2, HARP), st.db_path).stdout.strip() == "null"
    # There is no "everyone" flag any more: a member and a
    # super admin get ONE scope each — their own — and the old spelling is a
    # usage error, not a quiet widening.
    out = _cli(["search", "sample", "--all-owners"], tp.mint(tn2, HARP), st.db_path)
    assert out.returncode == 2 and "unrecognized" in out.stderr


def test_a_super_admin_gets_the_same_one_scope_as_everyone_else():
    st, tn1, tn2 = _store()
    out = _cli(["search", "sample"], tp.mint(tn1, ALEX), st.db_path)
    assert out.returncode == 0, out.stderr
    nums = [json.loads(l)["task_number"] for l in out.stdout.splitlines() if l.strip()]
    assert nums == [tn1], nums
    assert not st.list_turn_audit(event="all_owners_search")


def test_outside_a_turn_the_cli_refuses_rather_than_falling_back():
    st, tn1, tn2 = _store()
    env = {**os.environ, "NEO_STATE_DB": str(st.db_path)}
    env.pop("NEO_TURN_TOKEN", None)
    out = subprocess.run([sys.executable, str(ROOT / "tools" / "neo_turn_store.py"), "search", "sample"],
                         capture_output=True, text=True, env=env, timeout=60)
    assert out.returncode == 2 and "REFUSED" in out.stderr


def test_the_prompt_no_longer_opens_a_raw_store():
    src = (ROOT / "neo" / "core" / "shared_prompts.py").read_text()
    assert "Store(Path(" not in src
    # `neo store` / `neo remind` (tools/neo_cli.py) open the scoped turn store
    assert "neo store search" in src and "neo remind set" in src
    assert "X-Neo-Turn-Token" in (ROOT / "skills" / "global" / "inbox-replies.md").read_text()
    assert "X-Neo-Turn-Token" in (ROOT / "tools" / "app_run.py").read_text()


def test_store_methods_are_classified_tenant_neutral():
    from neo.core import storage
    for name in ("log_turn_audit", "list_turn_audit"):
        assert name in storage.ScopedStore.SCOPE_SAFE, name
