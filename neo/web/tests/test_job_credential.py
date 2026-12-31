"""A detached job's own vault-fill credential.

Browser work always runs as a background job, so the job needs its own vault
access. Pinned here: the credential is signed, bound and
domain-separated from the turn token; the loopback middleware lets it reach
ONLY its task's browser pane, the tab list and the redacted vault list (never
reveal, never another task, never a human tap); only a turn can mint one; it
revokes itself and is audited; detach mints it by default, never prints it,
hands it to the command, and revokes it when the command exits.
"""
from __future__ import annotations

import importlib.util
import json
import os
import sys
import time
from pathlib import Path

import pytest

_REPO_ROOT = Path(__file__).resolve().parents[3]
for _p in (str(_REPO_ROOT), str(_REPO_ROOT / "tools")):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from neo.core import job_credential as jc  # noqa: E402
from neo.core import turn_principal as tp  # noqa: E402

SECRET = b"unit-test-secret-" + b"q" * 24
WHO = "alex@example.com"


@pytest.fixture(autouse=True)
def _revocations(tmp_path, monkeypatch):
    monkeypatch.setenv("NEO_JOB_CRED_DIR", str(tmp_path / "jobcreds"))


# ------------------------------------------------------------------ token

def test_mint_verify_roundtrip_is_bound_to_task_requester_job():
    c = jc.mint(2786, WHO.upper(), "swap-cards", secret=SECRET)
    p = jc.verify(c["token"], secret=SECRET)
    assert p == {"task_number": 2786, "requester": WHO, "job": "swap-cards",
                 "jti": c["jti"], "expires_at": c["expires_at"]}
    assert jc.peek_task(c["token"]) == 2786


def test_expired_tampered_and_foreign_tokens_are_refused():
    c = jc.mint(1, WHO, "j", ttl_secs=120, now=1000, secret=SECRET)
    assert jc.verify(c["token"], now=1100, secret=SECRET)
    assert jc.verify(c["token"], now=1121, secret=SECRET) is None
    v, p64, sig = c["token"].split(".")
    body = json.loads(jc._unb64(p64))
    body["t"] = 2  # someone else's task
    forged = f"{v}.{jc._b64(json.dumps(body, separators=(',', ':'), sort_keys=True).encode())}.{sig}"
    assert jc.verify(forged, now=1100, secret=SECRET) is None
    assert jc.verify(c["token"], now=1100, secret=b"other" * 8) is None
    for junk in (None, "", "x", "j1..", "v1.a.b"):
        assert jc.verify(junk, secret=SECRET) is None


def test_ttl_is_clamped_and_requester_job_are_required():
    c = jc.mint(1, WHO, "j", ttl_secs=10 ** 9, now=0, secret=SECRET)
    assert c["expires_at"] == jc.MAX_TTL_SECS
    with pytest.raises(ValueError):
        jc.mint(1, "", "j", secret=SECRET)
    with pytest.raises(ValueError):
        jc.mint(1, WHO, "../evil", secret=SECRET)


def test_turn_token_and_job_credential_never_stand_in_for_each_other(monkeypatch):
    monkeypatch.setattr(tp, "_secret", lambda: SECRET)
    turn = tp.mint(2786, WHO)
    job = jc.mint(2786, WHO, "j")["token"]
    assert jc.verify(turn) is None
    assert tp.verify(job) is None
    # same payload signed by the other domain does not verify either
    payload = f"2786|{WHO}|{int(time.time()) + 600}"
    assert tp.verify(f"v1.{tp._b64(payload.encode())}.{jc._sign(payload, SECRET)}") is None


def test_revoke_is_durable_and_unknown_ids_fail_closed():
    c = jc.mint(1, WHO, "j", secret=SECRET)
    assert jc.verify(c["token"], secret=SECRET)
    assert jc.revoke(c["jti"]) is True
    assert jc.verify(c["token"], secret=SECRET) is None
    assert jc.is_revoked("not-hex!") is True
    assert jc.revoke("../../etc") is False


@pytest.mark.parametrize("method,path,ok", [
    ("GET", "/api/browser-pane/2786", True),
    ("POST", "/api/browser-pane/2786/act", True),
    ("POST", "/api/browser-pane/2786/pilot", True),
    ("POST", "/api/browser-pane/27860/act", False),
    ("POST", "/api/browser-pane/1/act", False),
    ("GET", "/api/browser-tabs", True),
    ("POST", "/api/browser-tabs", False),
    ("GET", "/api/vault", True),
    ("GET", "/api/vault/", True),
    ("POST", "/api/vault", False),
    ("POST", "/api/vault/abc/reveal", False),
    ("GET", "/api/vault/abc/otp", False),
    ("GET", "/api/vault/abc", False),
    ("POST", "/api/job-credentials", False),
    ("POST", "/api/job-credentials/revoke", True),
    ("POST", "/api/tasks/2786/messages", False),
    ("POST", "/api/tasks/2786/drafts/d/send", False),
    ("GET", "/api/integrations", False),
])
def test_scope_allowlist(method, path, ok):
    assert jc.allowed(method, path, 2786) is ok


# -------------------------------------------------------- the middleware

pytest.importorskip("authlib")
from fastapi.testclient import TestClient  # noqa: E402

from neo.web import turn_auth  # noqa: E402

HARP = "harp@example.com"
GUEST = "gus@example.com"
LOOP = ("127.0.0.1", 51000)


@pytest.fixture
def app(monkeypatch, tmp_path):
    monkeypatch.setenv("NEO_STATE_DB", str(tmp_path / "jobcred.db"))
    monkeypatch.setenv("VULCAN_MULTI_USER", "1")
    monkeypatch.setenv("VULCAN_ALLOWED_EMAILS", f"{WHO},{HARP},{GUEST}")
    monkeypatch.setenv("VULCAN_SESSION_SECRET", "test-secret-do-not-use-in-prod")
    monkeypatch.setenv("ECHO_PRIMARY_USER", WHO)
    monkeypatch.delenv("ECHO_TURN_API_AUTH", raising=False)
    turn_auth._AUDITED.clear()
    import neo.web.app as vulcan_app_mod
    a = vulcan_app_mod.create_app()
    st = a.state.store
    base = getattr(st, "_base", None) or st
    base.add_invited_user(WHO, role="super_admin"); base.set_user_role(WHO, "super_admin")
    base.add_invited_user(HARP, role="member"); base.set_user_role(HARP, "member")
    base.add_invited_user(GUEST, role="guest"); base.set_user_role(GUEST, "guest")
    tasks = {}
    for i, who in enumerate((WHO, HARP, GUEST)):
        tasks[who], _ = base.get_or_create_task(
            thread_ts=f"web-{i}", session_uuid=f"u{i}", conversation_id=None,
            local_task_id=f"web-{i}", user_message="pane work", now=1000 + i,
            task_kind="dm_claude", owner_email=who)
    a.state._t = {"tasks": tasks, "base": base}
    return a


def _client(app):
    return TestClient(app, base_url="http://127.0.0.1:8443", client=LOOP)


def _turn(tok):
    return {"accept": "application/json", tp.HEADER: tok}


def _job(tok):
    return {"accept": "application/json", jc.HEADER: tok}


def _mint(c, task, who, job="swap"):
    r = c.post("/api/job-credentials", headers=_turn(tp.mint(task, who)), json={"job": job})
    assert r.status_code == 200, r.text
    return r.json()


def _events(base, event):
    return [r for r in base.list_turn_audit(limit=200) if r.get("event") == event]


def test_a_turn_mints_a_credential_for_its_own_task(app):
    t = app.state._t["tasks"]
    with _client(app) as c:
        out = _mint(c, t[HARP], HARP)
    assert out["ok"] and out["task_number"] == t[HARP]
    p = jc.verify(out["token"])
    assert p and p["requester"] == HARP and p["job"] == "swap"
    rows = _events(app.state._t["base"], "job_cred_mint")
    assert rows and out["jti"] in rows[-1]["detail"]
    assert out["token"] not in json.dumps(rows)  # ids only, never the token


def test_only_a_turn_may_mint(app):
    t = app.state._t["tasks"]
    with _client(app) as c:
        assert c.post("/api/job-credentials", json={"job": "x"},
                      headers={"accept": "application/json"}).status_code in (401, 403)
        tok = _mint(c, t[HARP], HARP)["token"]
        r = c.post("/api/job-credentials", headers=_job(tok), json={"job": "child"})
        assert r.status_code == 403  # a job cannot mint another one
        r = c.post("/api/job-credentials", headers=_turn(tp.mint(t[GUEST], GUEST)),
                   json={"job": "x"})
        assert r.status_code == 403 and r.json().get("error") == "guest_no_vault"
        r = c.post("/api/job-credentials", headers=_turn(tp.mint(t[HARP], HARP)),
                   json={"job": "../bad"})
        assert r.status_code == 400


def test_the_credential_reaches_only_its_scope(app):
    t = app.state._t["tasks"]
    base = app.state._t["base"]
    with _client(app) as c:
        tok = _mint(c, t[HARP], HARP)["token"]
        # in scope: its task's pane + the redacted vault list
        assert c.get(f"/api/browser-pane/{t[HARP]}", headers=_job(tok)).status_code == 200
        assert c.get("/api/vault", headers=_job(tok)).status_code == 200
        # out of scope: another task's pane, reveal, task messages, integrations
        for method, path in (("GET", f"/api/browser-pane/{t[WHO]}"),
                             ("POST", "/api/vault/abc/reveal"),
                             ("GET", "/api/vault/abc/otp"),
                             ("POST", f"/api/tasks/{t[HARP]}/messages"),
                             ("GET", "/api/integrations")):
            r = c.request(method, path, headers=_job(tok), json={})
            assert r.status_code == 403, (path, r.status_code)
            assert r.json().get("error") in ("job_token_scope", "human_tap_only"), path
        # a human tap is refused as a tap, before scope
        r = c.post(f"/api/tasks/{t[HARP]}/drafts/d1/send", headers=_job(tok), json={})
        assert r.status_code == 403
    assert _events(base, turn_auth.JOB_REFUSED_EVENT)


def test_a_job_token_from_off_box_is_not_a_login(app):
    t = app.state._t["tasks"]
    with _client(app) as c:
        tok = _mint(c, t[HARP], HARP)["token"]
    remote = TestClient(app, base_url="http://127.0.0.1:8443", client=("203.0.113.9", 4000))
    with remote as c:
        r = c.get(f"/api/browser-pane/{t[HARP]}", headers=_job(tok))
        assert r.status_code in (401, 403)


def test_revoke_ends_it_and_is_audited(app):
    t = app.state._t["tasks"]
    with _client(app) as c:
        out = _mint(c, t[HARP], HARP)
        tok = out["token"]
        r = c.post("/api/job-credentials/revoke", headers=_job(tok), json={})
        assert r.status_code == 200 and r.json()["revoked"] == out["jti"]
        assert c.get(f"/api/browser-pane/{t[HARP]}", headers=_job(tok)).status_code in (401, 403)
        # a turn token cannot use the job revoke route
        r = c.post("/api/job-credentials/revoke", headers=_turn(tp.mint(t[HARP], HARP)), json={})
        assert r.status_code == 403
    rows = _events(app.state._t["base"], "job_cred_revoke")
    assert rows and out["jti"] in rows[-1]["detail"]


# ------------------------------------------------------- social_browser

def test_pane_calls_prefer_the_job_credential(monkeypatch):
    from neo.domain import social_browser as sb
    # Inside a background job the real job folder would answer instead.
    monkeypatch.delenv("NEO_JOB_DIR", raising=False)
    monkeypatch.setenv("NEO_TURN_TOKEN", "turn-tok")
    monkeypatch.setenv("NEO_JOB_TOKEN", "job-tok")
    assert sb._pane_auth_headers() == {"X-Neo-Job-Token": "job-tok"}
    monkeypatch.delenv("NEO_JOB_TOKEN")
    assert sb._pane_auth_headers() == {"X-Neo-Turn-Token": "turn-tok"}
    monkeypatch.delenv("NEO_TURN_TOKEN")
    monkeypatch.delenv("ECHO_TURN_TOKEN", raising=False)
    assert sb._pane_auth_headers() == {}


# ------------------------------------------------------------- detach

_P = _REPO_ROOT / "tools" / "detach.py"
_spec = importlib.util.spec_from_file_location("detach_jobcred_under_test", _P)
detach = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(detach)

FAKE_JOB_TOKEN = "j1.fake-job-token-value.sig"


class _Host:
    """A stand-in for the loopback host: records calls, never a token in a log."""

    def __init__(self, mint_ok=True):
        self.calls, self.mint_ok, self.n = [], mint_ok, 0

    def __call__(self, path, body, headers, env=None, timeout=5.0):
        self.calls.append((path, dict(body), sorted(headers)))
        if path == detach.MINT_PATH:
            if not self.mint_ok:
                return 403, {"ok": False, "error": "guest_no_vault"}
            self.n += 1
            return 200, {"ok": True, "token": f"{FAKE_JOB_TOKEN}{self.n}",
                         "jti": f"{self.n:024x}", "expires_at": 9999999999}
        if path == detach.REVOKE_PATH:
            return 200, {"ok": True}
        return 404, {}


@pytest.fixture
def launch_env(monkeypatch, tmp_path):
    monkeypatch.setenv("NEO_DETACH_NO_CRON", "1")
    monkeypatch.setenv("NEO_TURN_TOKEN", "turn-token-for-test")
    monkeypatch.setenv("NEO_TASK_NUMBER", "2786")
    monkeypatch.setenv("NEO_JOB_TOKEN", "inherited-parent-job-token")
    monkeypatch.setattr(detach, "_wake", lambda *a, **k: None)
    monkeypatch.setattr(detach, "_cancel", lambda *a, **k: None)
    monkeypatch.setattr(detach, "_start", lambda jd: 0)
    host = _Host()
    monkeypatch.setattr(detach, "_loopback_post", host)
    return tmp_path, host


def test_launch_mints_by_default_and_keeps_the_token_out_of_stdout_and_job_json(launch_env):
    ws, host = launch_env
    out = detach.cmd_launch("swap", ["true"], cwd=ws, check_in_min=45)
    assert out["vault"] is True and "vault_unavailable" not in out
    jd = Path(out["dir"])
    env = detach._read_env(jd)
    job = json.loads((jd / "job.json").read_text())
    assert env["NEO_JOB_TOKEN"] == f"{FAKE_JOB_TOKEN}1"  # never the inherited one
    assert FAKE_JOB_TOKEN not in (jd / "env.json").read_text(), "only a pointer"
    for f in (jd / "env.json", detach._sdir(jd) / "env.json"):
        assert oct(f.stat().st_mode & 0o777) == "0o600"
    assert FAKE_JOB_TOKEN not in json.dumps(out) + (jd / "job.json").read_text()
    assert job["job_cred"]["jti"] == f"{1:024x}"
    path, body, hdrs = host.calls[0]
    assert path == detach.MINT_PATH and body == {"job": "swap"} and hdrs == ["X-Neo-Turn-Token"]


def test_no_vault_and_mint_failures_say_why(launch_env, monkeypatch):
    ws, host = launch_env
    out = detach.cmd_launch("plain", ["true"], cwd=ws, check_in_min=45, vault=False)
    assert out["vault"] is False and out["vault_unavailable"] == "--no-vault"
    assert "NEO_JOB_TOKEN" not in detach._read_env(Path(out["dir"]))
    assert not host.calls
    monkeypatch.setattr(detach, "_loopback_post", _Host(mint_ok=False))
    out = detach.cmd_launch("guest", ["true"], cwd=ws, check_in_min=45)
    assert out["vault"] is False and out["vault_unavailable"] == "guest_no_vault"


def test_the_command_gets_the_credential_and_it_is_revoked_at_exit(launch_env, monkeypatch):
    ws, host = launch_env
    out = detach.cmd_launch("swap", ["true"], cwd=ws, check_in_min=45)
    jd = Path(out["dir"])
    seen = {}

    def fake_run(jd_, job, repo=None, store=None):
        # what the runner process sees: the saved environment is its os.environ
        seen["tok"] = detach._read_env(jd_).get("NEO_JOB_TOKEN")
        return 0
    monkeypatch.setattr(detach, "_run_with_auth", fake_run)
    assert detach.cmd_run(jd) == 0
    assert seen["tok"] == f"{FAKE_JOB_TOKEN}1"
    job = json.loads((jd / "job.json").read_text())
    assert job["job_cred"].get("revoked_at") and job["state"] == "done"
    assert host.calls[-1][0] == detach.REVOKE_PATH and host.calls[-1][2] == ["X-Neo-Job-Token"]


def test_rearm_of_a_finished_or_unstarted_job_revokes_the_old(launch_env):
    ws, host = launch_env
    out = detach.cmd_launch("long", ["sleep", "1"], cwd=ws, check_in_min=45)
    jd = Path(out["dir"])
    r = detach.cmd_rearm("long", ws, 60)
    assert r["rearmed"] and r["vault"] is True
    env = detach._read_env(jd)
    job = json.loads((jd / "job.json").read_text())
    assert env["NEO_JOB_TOKEN"] == f"{FAKE_JOB_TOKEN}2"
    assert job["job_cred"]["jti"] == f"{2:024x}" and not job["job_cred"].get("revoked_at")
    assert [c[0] for c in host.calls] == [detach.MINT_PATH, detach.MINT_PATH, detach.REVOKE_PATH]


def test_rearm_never_revokes_the_token_a_running_job_holds(launch_env, monkeypatch):
    """Regression: rearm revoked the token the live process had in
    its env, so every later pane call was 401 not_signed_in."""
    ws, host = launch_env
    out = detach.cmd_launch("long", ["sleep", "1"], cwd=ws, check_in_min=45)
    jd = Path(out["dir"])
    (jd / "pid").write_text(str(os.getpid()))  # the job is running
    r = detach.cmd_rearm("long", ws, 60)
    assert r["rearmed"] and r["vault"] is True
    assert [c[0] for c in host.calls] == [detach.MINT_PATH, detach.MINT_PATH]  # no revoke
    held = detach._sdir(jd) / detach.PRIOR_CREDS_FILE
    assert held.parent != jd
    prior = json.loads(held.read_text())
    assert prior[0]["token"] == f"{FAKE_JOB_TOKEN}1"
    assert oct(held.stat().st_mode & 0o777) == "0o600"
    assert FAKE_JOB_TOKEN not in (jd / "job.json").read_text() + json.dumps(r)
    # the job ends: BOTH the fresh and the superseded credential are revoked
    monkeypatch.setattr(detach, "_run_with_auth", lambda *a, **k: 0)
    host.calls.clear()
    assert detach.cmd_run(jd) == 0
    assert [c[0] for c in host.calls] == [detach.REVOKE_PATH, detach.REVOKE_PATH]
    assert not held.exists()
    job = json.loads((jd / "job.json").read_text())
    assert job["job_cred"].get("revoked_at") and job["job_cred_prior_revoked"] == 1


def test_clients_reread_the_job_token_from_env_json_per_call(tmp_path, monkeypatch):
    from neo.core import job_credential as jc
    from neo.domain import social_browser as sb
    jd = tmp_path / "job"
    jd.mkdir()
    monkeypatch.setenv("NEO_JOB_TOKEN", "captured-at-exec")
    monkeypatch.setenv("NEO_JOB_DIR", str(jd))
    assert jc.current_token() == "captured-at-exec"  # no env.json yet
    detach._write_json(jd / "env.json", {"NEO_JOB_TOKEN": "fresh-after-rearm"}, mode=0o600)
    assert jc.current_token() == "fresh-after-rearm"
    assert sb._pane_auth_headers() == {"X-Neo-Job-Token": "fresh-after-rearm"}
    os.chmod(jd / "env.json", 0o644)  # not private: never trusted
    assert jc.current_token() == "captured-at-exec"


def test_the_runner_points_the_job_at_its_own_dir(tmp_path):
    class _So:
        CREDENTIAL_ENV_NAMES = ()
    out = detach._pin_routed_env(tmp_path, {"PATH": "/usr/bin", "NEO_JOB_DIR": "/elsewhere"}, _So)
    assert out["NEO_JOB_DIR"] == str(tmp_path.resolve())


def test_the_job_token_survives_the_worker_auth_router(tmp_path, monkeypatch):
    """The real runner path: _run_with_auth strips Claude credentials and
    store paths, but the job credential must reach the command."""
    from neo.web.tests import test_detach_worker_auth as wa
    from neo.core import spawn_options as so
    monkeypatch.setattr(so, "org_card_api_key", lambda: "")
    monkeypatch.setattr(so, "billing_policy", lambda store=None: so.POLICY_SEAT_THEN_KEY)
    monkeypatch.setattr(so, "_service_root", lambda: tmp_path)
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    repo = wa._repo(tmp_path)
    jd, job = wa._job(tmp_path, "import os;open('seen','w').write("
                                "'yes' if os.environ.get('NEO_JOB_TOKEN')=='j1.x.y' else 'no')")
    monkeypatch.setattr(wa.detach.os, "environ", {"NEO_TURN_TOKEN": wa._token(), "PATH": "/bin",
                                                  "HOME": str(tmp_path), "NEO_JOB_TOKEN": "j1.x.y"})
    rc = wa.detach._run_with_auth(jd, job, repo, store=wa.FakeStore())
    assert rc == 0
    assert (tmp_path / "seen").read_text() == "yes"
