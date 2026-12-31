"""`neo remind` and the turn store must not answer turn_token_invalid to a
long-lived job.

A DETACHED JOB books its finish / died wake with the turn token it saved in
env.json at launch, which can be hours or weeks after that token's 6h life
ended (jobs like acme-host-101-20260101 or sample-feed). The runner now
re-mints a short token for exactly the job's own principal. And a refusal now
says WHY (expired | bad_signature | malformed), on the wire, in the audit row
and in the CLI's message.

Mutation checks (each was run): drop the ``_renew_turn_token`` call in
``_wake`` and test_wake_books_with_a_renewed_token fails; drop the task check
in ``_renew_turn_token`` and test_renewal_never_widens_the_principal fails;
drop the signature-before-expiry order in ``check`` and
test_expired_is_only_said_about_a_genuine_token fails; drop ``reason`` from
the broker refusal and test_route_refusal_carries_the_reason fails.
"""
from __future__ import annotations

import asyncio
import importlib.util
import json
import sys
import tempfile
import time
import types
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[3]
for _p in (str(ROOT), str(ROOT / "tools")):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from neo.core import turn_principal as tp  # noqa: E402

_spec = importlib.util.spec_from_file_location("detach_tok4242", ROOT / "tools" / "detach.py")
detach = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(detach)

_spec2 = importlib.util.spec_from_file_location("ets_tok4242", ROOT / "tools" / "neo_turn_store.py")
ets = importlib.util.module_from_spec(_spec2)
_spec2.loader.exec_module(ets)

SECRET = "test-session-secret-" + "k" * 20
KEY = SECRET.encode()
WHO = "requester@example.com"
TASK = 4242


@pytest.fixture(autouse=True)
def _env(monkeypatch, tmp_path):
    monkeypatch.setenv("VULCAN_SESSION_SECRET", SECRET)
    # The instance env file lives in tmp, never the box's real one.
    monkeypatch.setenv("NEO_ENV_FILE", str(tmp_path / "data" / "neo.env"))
    for k in ("NEO_TURN_TOKEN", "ECHO_TURN_TOKEN", "NEO_DETACH_FAKE_WAKE",
              "ECHO_DETACH_FAKE_WAKE", "ECHO_TURN_TOKEN_ENFORCE"):
        monkeypatch.delenv(k, raising=False)


def _repo(tmp_path, secret=SECRET):
    (tmp_path / "data").mkdir(exist_ok=True)
    (tmp_path / "data" / "neo.env").write_text(
        "FOO=1\n" + (f"VULCAN_SESSION_SECRET={secret}\n" if secret else ""))
    return tmp_path


def _tok(task=TASK, who=WHO, exp_in=3600, secret=KEY, now=None):
    now = int(time.time()) if now is None else now
    return tp.mint(task, who, ttl_secs=exp_in, now=now, secret=secret)


# ------------------------------------------------------------ check()

def test_check_names_the_reason_and_verify_is_unchanged():
    now = 1_800_000_000
    good = _tok(now=now)
    assert tp.check(good, now=now, secret=KEY)[0]["task_number"] == TASK
    assert tp.check(None, secret=KEY) == (None, "missing")
    assert tp.check("", secret=KEY) == (None, "missing")
    assert tp.check("v1.garbage", secret=KEY) == (None, "malformed")
    assert tp.check("v2.a.b", secret=KEY) == (None, "malformed")
    assert tp.check(good, now=now, secret=b"other")[1] == "bad_signature"
    assert tp.check(good, now=now + 3601, secret=KEY) == (None, "expired")
    # verify stays dict-or-None, same answers
    assert tp.verify(good, now=now, secret=KEY)["requester"] == WHO
    assert tp.verify(good, now=now + 3601, secret=KEY) is None
    assert tp.verify("junk", secret=KEY) is None


def test_expired_is_only_said_about_a_genuine_token():
    """A forged token with a past expiry is a bad signature, never 'expired'
    (and allow_expired never hands back a forged principal)."""
    now = 1_800_000_000
    forged = _tok(now=now - 10 * 3600, secret=b"attacker")
    assert tp.check(forged, now=now, secret=KEY)[1] == "bad_signature"
    assert tp.check(forged, now=now, secret=KEY, allow_expired=True) == (None, "bad_signature")
    old = _tok(now=now - 10 * 3600)
    p, why = tp.check(old, now=now, secret=KEY, allow_expired=True)
    assert why == "" and p["expires_at"] < now


# ------------------------------------------------------- the route reason

class _Req:
    def __init__(self, store, token):
        self.app = types.SimpleNamespace(state=types.SimpleNamespace(store=store))
        self.client = types.SimpleNamespace(host="127.0.0.1")
        self.headers = {tp.HEADER: token}
        self.url = types.SimpleNamespace(path="/internal/turn/store")

    async def json(self):
        return {"cmd": "whoami"}


def test_route_refusal_carries_the_reason():
    from neo.core.storage import Store
    from neo.web.routes import turn_store as R
    st = Store(Path(tempfile.mktemp(suffix=".db")))
    expired = tp.mint(TASK, WHO, ttl_secs=-60)
    resp = asyncio.run(R.turn_store_call(_Req(st, expired)))
    out = json.loads(resp.body)
    assert resp.status_code == 403
    assert out == {"ok": False, "error": "turn_token_invalid", "reason": "expired"}
    forged = tp.mint(TASK, WHO, secret=b"elsewhere")
    out = json.loads(asyncio.run(R.turn_store_call(_Req(st, forged))).body)
    assert out["reason"] == "bad_signature"
    details = [r["detail"] for r in st.list_turn_audit(event="turn_token_invalid")]
    assert any(d.endswith("reason=expired") for d in details)
    assert any(d.endswith("reason=bad_signature") for d in details)


# ---------------------------------------------------- the CLI's message

def test_cli_message_is_actionable(monkeypatch):
    class _Resp:
        def __init__(self, body):
            self.body = body

        def read(self):
            return self.body

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

    import urllib.request
    body = json.dumps({"ok": False, "error": "turn_token_invalid", "reason": "expired"}).encode()
    monkeypatch.setattr(urllib.request, "urlopen", lambda *a, **k: _Resp(body))
    monkeypatch.setenv("NEO_TURN_TOKEN", tp.mint(TASK, WHO, ttl_secs=-60))
    monkeypatch.setenv("NEO_TURN_STORE_URL", "http://127.0.0.1:1/internal/turn/store")
    with pytest.raises(ets.NotATurn) as e:
        ets.principal()
    msg = str(e.value)
    assert "turn_token_invalid (expired)" in msg and "neo detach rearm" in msg
    assert "secret" in ets.refusal_hint("turn store: turn_token_invalid (bad_signature)")
    assert ets.refusal_hint("turn store: refused") == ""


def test_cli_local_refusal_says_expired(monkeypatch):
    """No store URL (an in-process turn that holds the secret): the local
    check names the reason instead of 'not inside a Neo turn'."""
    monkeypatch.delenv("NEO_TURN_STORE_URL", raising=False)
    monkeypatch.delenv("ECHO_TURN_STORE_URL", raising=False)
    monkeypatch.setenv("NEO_TURN_TOKEN", tp.mint(TASK, WHO, ttl_secs=-60))
    with pytest.raises(ets.NotATurn) as e:
        ets.principal()
    assert "turn_token_invalid (expired)" in str(e.value)
    # Without the real secret this process cannot judge: no false 'bad_signature'.
    monkeypatch.delenv("VULCAN_SESSION_SECRET")
    with pytest.raises(ets.NotATurn) as e:
        ets.principal()
    assert "bad_signature" not in str(e.value)


def test_api_turn_auth_logs_the_reason(caplog):
    from neo.web import turn_auth as TA
    scope = {"type": "http", "path": "/api/reminders", "method": "GET",
             "client": ("127.0.0.1", 5555),
             "headers": [(b"x-neo-turn-token", tp.mint(TASK, WHO, ttl_secs=-60).encode())]}
    with caplog.at_level("INFO", logger="neo.web.turn_auth"):
        assert TA.resolve(scope) is None
    assert any("reason=expired" in r.getMessage() and "/api/reminders" in r.getMessage()
               for r in caplog.records)


# ------------------------------------------------ detach token renewal

def _job(created_at, task=TASK, who=WHO):
    return {"name": "j", "task_number": task, "requester": who, "created_at": created_at}


def test_an_expired_job_token_is_renewed_for_the_same_principal(tmp_path):
    repo = _repo(tmp_path)
    now = 1_800_000_000
    launched = now - 3 * 86400
    env = {"NEO_TURN_TOKEN": _tok(now=launched - 3600, exp_in=6 * 3600),
           "ECHO_TURN_TOKEN": "stale-twin", "OTHER": "x"}
    out, note = detach._renew_turn_token(env, _job(launched), repo, now=now)
    assert note == "turn token renewed"
    p = tp.verify(out["NEO_TURN_TOKEN"], now=now, secret=KEY)
    assert p == {"task_number": TASK, "requester": WHO,
                 "expires_at": now + detach.RENEWED_TTL_SECS}
    assert "ECHO_TURN_TOKEN" not in out and out["OTHER"] == "x"
    assert env["NEO_TURN_TOKEN"] != out["NEO_TURN_TOKEN"]  # caller's dict untouched


def test_a_live_token_is_left_alone_and_near_expiry_is_renewed(tmp_path):
    repo = _repo(tmp_path)
    now = 1_800_000_000
    live = _tok(now=now, exp_in=3600)
    out, note = detach._renew_turn_token({"NEO_TURN_TOKEN": live}, _job(now - 60), repo, now=now)
    assert note is None and out["NEO_TURN_TOKEN"] == live
    close = _tok(now=now, exp_in=60)
    out, note = detach._renew_turn_token({"NEO_TURN_TOKEN": close}, _job(now - 60), repo, now=now)
    assert note == "turn token renewed" and out["NEO_TURN_TOKEN"] != close


def test_renewal_never_widens_the_principal(tmp_path):
    repo = _repo(tmp_path)
    now = 1_800_000_000
    launched = now - 86400
    dead = _tok(now=launched - 60, exp_in=600)
    cases = [
        ({"NEO_TURN_TOKEN": _tok(task=17, now=launched - 60, exp_in=600)}, _job(launched), "another task"),
        ({"NEO_TURN_TOKEN": dead}, _job(launched, who="eve@example.com"), "requester"),
        ({"NEO_TURN_TOKEN": _tok(now=launched - 60, exp_in=600, secret=b"forged")},
         _job(launched), "bad_signature"),
        ({"NEO_TURN_TOKEN": _tok(now=launched - 9000, exp_in=600)}, _job(launched), "already expired"),
        ({"NEO_TURN_TOKEN": dead}, _job(launched, task=None), "no task"),
        ({"NEO_TURN_TOKEN": _tok(now=now - 60 * 86400, exp_in=600)},
         _job(now - 60 * 86400 + 1), "too long ago"),
    ]
    for env, job, why in cases:
        out, note = detach._renew_turn_token(env, job, repo, now=now)
        assert out["NEO_TURN_TOKEN"] == env["NEO_TURN_TOKEN"], why
        assert note and why in note, (why, note)


def test_a_secret_in_the_jobs_own_env_is_never_used(tmp_path):
    """The job env is the launcher's; only the deployed .env's secret signs."""
    repo = _repo(tmp_path, secret=None)
    now = 1_800_000_000
    env = {"NEO_TURN_TOKEN": _tok(now=now - 86400, exp_in=600),
           "VULCAN_SESSION_SECRET": SECRET}
    out, note = detach._renew_turn_token(env, _job(now - 86400), repo, now=now)
    assert out["NEO_TURN_TOKEN"] == env["NEO_TURN_TOKEN"]
    assert "no service secret" in note


def test_wake_books_with_a_renewed_token(tmp_path, monkeypatch):
    """The finish wake of a job that outlived its token reaches the store
    with a LIVE token for the job's own principal."""
    repo = _repo(tmp_path)
    monkeypatch.setattr(detach, "REPO", repo)
    seen = {}

    fake_ets = types.ModuleType("neo_turn_store")
    fake_ets.principal = lambda: {"requester": WHO}

    def _turn_store():
        import os
        seen["token"] = os.environ.get("NEO_TURN_TOKEN")
        return object()
    fake_ets.turn_store = _turn_store
    fake_rem = types.ModuleType("neo.core.reminders")
    fake_rem.schedule = lambda store, **kw: {"id": 77}
    import neo.core
    monkeypatch.setitem(sys.modules, "neo_turn_store", fake_ets)
    monkeypatch.setitem(sys.modules, "neo.core.reminders", fake_rem)
    monkeypatch.setattr(neo.core, "reminders", fake_rem, raising=False)

    launched = int(time.time()) - 2 * 86400
    env = {"NEO_TURN_TOKEN": _tok(now=launched - 60, exp_in=6 * 3600),
           "NEO_TURN_STORE_URL": "http://127.0.0.1:1/internal/turn/store"}
    job = _job(launched)
    assert detach._wake(job, "done", delay=30, env=env) == 77
    p = tp.verify(seen["token"], secret=KEY)
    assert p and p["task_number"] == TASK and p["requester"] == WHO
    assert not job.get("wake_errors")
