"""Detached workers ride THE router: seat first, org key second, login file never.

A detached job starts on the requester's seat and falls to the org key only when
that seat is timed out, through the one router the whole system uses.
detach verifies who asked and calls spawn_options.auth_env;
these tests pin that the outcome is the router's, not a private one.
"""
import importlib.util
import json
import sys
import time
from pathlib import Path

import pytest

_P = Path(__file__).resolve().parents[3] / "tools" / "detach.py"
_spec = importlib.util.spec_from_file_location("detach_under_test", _P)
detach = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(detach)

from neo.core import spawn_options as so  # noqa: E402
_REAL_OPEN_STORE = detach._open_store  # the autouse _iso stubs it per test
from neo.core import turn_principal as tp  # noqa: E402

FAKE = "sk-ant-api03-" + "x" * 20
SEAT = "sk-ant-oat01-" + "s" * 20
SECRET = "test-session-secret-" + "z" * 20
WHO = "avery@org7.example"


class FakeStore:
    """Just the seat + ledger surface spawn_options reads/writes."""

    def __init__(self, token=SEAT, seat_first=True, parked_until=0):
        self.token, self.seat_first, self.until = token, seat_first, parked_until
        self.parked, self.meters, self.spend = [], [], []

    def get_user(self, email):  # the router checks the requester is a user (4158 r3)
        return {"email": email}

    def get_user_settings(self, who):
        return {"seat_first": self.seat_first}

    def get_seat_token(self, who):
        if self.until > time.time():
            return None
        return self.token

    def seat_status(self, who):
        return {"connected": bool(self.token), "exhausted_until": self.until}

    def mark_seat_exhausted(self, who, until, error=None):
        self.until = until
        self.parked.append((who, until))

    def log_seat_turn(self, **kw):
        self.meters.append(kw)

    def log_model_spend(self, **kw):
        self.spend.append(kw)

    def note_meter_change(self, who, meter):
        return None


@pytest.fixture(autouse=True)
def _iso(monkeypatch, tmp_path):
    monkeypatch.setattr(so, "org_card_api_key", lambda: "")
    monkeypatch.setattr(so, "billing_policy", lambda store=None: so.POLICY_SEAT_THEN_KEY)
    # the instance env file (paths.env_file()) lives in tmp_path: the router
    # and verified_requester both read it there.
    monkeypatch.setenv("NEO_ENV_FILE", str(tmp_path / "neo.env"))
    monkeypatch.setattr(so, "_service_root", lambda: tmp_path)
    monkeypatch.setattr(detach, "_open_store", lambda repo=None: None)
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)


def _repo(tmp_path, line=f"ANTHROPIC_API_KEY={FAKE}"):
    (tmp_path / "neo.env").write_text(
        f"FOO=1\n{line}\nVULCAN_SESSION_SECRET={SECRET}\n")
    return tmp_path


def _token(who=WHO, secret=SECRET, ttl=3600, task=4158):
    exp = int(time.time()) + ttl
    payload = f"{task}|{who}|{exp}"
    return f"v1.{tp._b64(payload.encode())}.{tp._sign(payload, secret.encode())}"


# ---------------------------------------------------------------- order

def _auth(base, requester=WHO, store="default"):
    return detach.resolve_worker_auth(
        base, requester=requester, store=FakeStore() if store == "default" else store)


def test_seat_to_seat(tmp_path):
    _repo(tmp_path)
    env, meter = _auth({"PATH": "/bin"})
    assert meter == so.SEAT_METER
    assert env["CLAUDE_CODE_OAUTH_TOKEN"] == SEAT
    assert env["ANTHROPIC_API_KEY"] == ""  # blank: the org key must not outrank


def test_inherited_org_key_does_not_outrank_seat(tmp_path):
    _repo(tmp_path)
    env, meter = _auth({"ANTHROPIC_API_KEY": FAKE})
    assert meter == so.SEAT_METER and env["CLAUDE_CODE_OAUTH_TOKEN"] == SEAT
    assert not env.get("ANTHROPIC_API_KEY")


# The org key is authorised for THREE reasons only, each named on the
# Decision; everything else below is a refusal .
@pytest.mark.parametrize("store,reason", [
    (FakeStore(parked_until=int(time.time()) + 3600), so.REASON_SEAT_PARKED),
    (FakeStore(token=None), so.REASON_NO_SEAT),
    (FakeStore(seat_first=False), so.REASON_SEAT_OFF),
])
def test_parked_or_explicitly_no_seat_to_org(tmp_path, store, reason):
    _repo(tmp_path)
    d = _auth({}, store=store)
    assert (d.meter, d.reason) == (so.API_METER, reason)
    assert d.env["ANTHROPIC_API_KEY"] == FAKE
    assert not d.env.get("CLAUDE_CODE_OAUTH_TOKEN")


class _BrokenStore(FakeStore):
    def get_seat_token(self, who):
        raise RuntimeError("database is locked")


@pytest.mark.parametrize("store", [None, object(), _BrokenStore()])
def test_store_outage_refuses_never_org(tmp_path, store):
    """No store / a store with no seat lookups / a raising lookup: "the lookup
    broke" is not evidence the seat is parked."""
    _repo(tmp_path)
    d = _auth({"ANTHROPIC_API_KEY": FAKE}, store=store)
    assert (d.meter, d.reason) == (so.REFUSED_METER, so.REFUSE_STORE_UNAVAILABLE)
    assert d.env["ANTHROPIC_API_KEY"] == "" and FAKE not in json.dumps(d.env)


def test_no_requester_refuses_never_org(tmp_path):
    _repo(tmp_path)
    d = _auth({"ANTHROPIC_API_KEY": FAKE}, requester=None)
    assert (d.meter, d.reason) == (so.REFUSED_METER, so.REFUSE_UNKNOWN_PRINCIPAL)
    assert d.env["ANTHROPIC_API_KEY"] == "" and not d.authorized
    with pytest.raises(so.Unauthorized):
        d.require()


def test_refused_env_points_home_away_from_the_login_file(tmp_path):
    d = _auth({"HOME": str(tmp_path)}, requester=None)
    assert d.env["HOME"] != str(tmp_path)
    assert not Path(d.env["HOME"]).exists()


def test_outcome_is_the_routers_exactly(tmp_path):
    """detach adds nothing: same input, same decision as auth_env."""
    _repo(tmp_path)
    for store in (FakeStore(), FakeStore(token=None), FakeStore(seat_first=False)):
        base = {"PATH": "/bin", "CLAUDE_CODE_OAUTH_TOKEN": "box-login"}
        want = so.auth_env(dict(base), WHO, store)
        got = detach.resolve_worker_auth(dict(base), requester=WHO, store=store)
        assert (got.env, got.meter, got.reason) == (want.env, want.meter, want.reason)


def test_no_private_router_left_in_detach():
    src = _P.read_text()
    for gone in ("_org_card_key", "_service_env_key", "org_card_api_key",
                 "NoWorkerCredential", "_seat_rate_limited", "NEO_DETACH_NO_ORG_KEY"):
        assert gone not in src, gone


def test_none_refuses_never_login_file(tmp_path, monkeypatch, capsys):
    (tmp_path / "neo.env").write_text(
        f"ANTHROPIC_API_KEY=sk-ant-oat01-abc\nVULCAN_SESSION_SECRET={SECRET}\n")  # oat is not a key
    jd, job = _job(tmp_path, "open('runs','a').write('x')")
    # a CLAUDE launch is what a refused decision stops; a
    # non-Claude job runs credential-free instead (test_..._routing_invariant)
    job["cmd"] = _claude_shim(tmp_path, "open('runs','a').write('x')")
    monkeypatch.setattr(detach.os, "environ", {"NEO_TURN_TOKEN": _token(), "PATH": "/bin",
                                               "HOME": str(tmp_path)})
    store = FakeStore(token=None)
    rc = detach._run_with_auth(jd, job, tmp_path, store=store)
    assert rc == 126 and not (tmp_path / "runs").exists()
    assert "REFUSED" in capsys.readouterr().out
    assert not store.meters  # a refused run is not a metered run


def test_seat_only_without_seat_refuses(tmp_path, monkeypatch, capsys):
    _repo(tmp_path)
    monkeypatch.setattr(so, "billing_policy", lambda store=None: so.POLICY_SEAT_ONLY)
    monkeypatch.setenv("NEO_SEAL_ROOT", str(tmp_path / "seal"))
    jd, job = _job(tmp_path, "open('runs','a').write('x')")
    # a CLAUDE launch is what a refused decision stops; a
    # non-Claude job runs credential-free instead (test_..._routing_invariant)
    job["cmd"] = _claude_shim(tmp_path, "open('runs','a').write('x')")
    monkeypatch.setattr(detach.os, "environ", {"NEO_TURN_TOKEN": _token(), "PATH": "/bin"})
    rc = detach._run_with_auth(jd, job, tmp_path, store=FakeStore(token=None))
    assert rc == 126 and not (tmp_path / "runs").exists()
    assert "REFUSED" in capsys.readouterr().out


# ---------------------------------------------------------- who is asking

def test_requester_comes_from_verified_token(tmp_path):
    repo = _repo(tmp_path)
    vr = detach.verified_requester
    assert vr({"NEO_TURN_TOKEN": _token()}, repo, WHO, 4158) == WHO
    assert vr({"NEO_TURN_TOKEN": _token()}, repo, None, 4158) == WHO
    # forged NEO_REQUESTER / job hint, someone else's token, bad signature, expired
    assert vr({"NEO_TURN_TOKEN": _token()}, repo, "eve@x.com", 4158) is None
    assert vr({"NEO_REQUESTER": WHO}, repo, WHO, 4158) is None
    assert vr({"NEO_TURN_TOKEN": _token(secret="nope")}, repo, None, 4158) is None
    assert vr({"NEO_TURN_TOKEN": _token(ttl=-10)}, repo, None, 4158) is None


def test_signed_task_must_be_the_jobs_task(tmp_path):
    """A token minted for task 17 cannot bill (or ledger into) task 4158."""
    repo = _repo(tmp_path)
    vr = detach.verified_requester
    assert vr({"NEO_TURN_TOKEN": _token(task=17)}, repo, WHO, 4158) is None
    assert vr({"NEO_TURN_TOKEN": _token()}, repo, WHO, None) is None
    assert vr({"NEO_TURN_TOKEN": _token()}, repo, WHO, "not-a-number") is None


def test_secret_comes_only_from_the_deployed_env(tmp_path):
    """The job's own env is attacker-controlled: a secret placed there, with
    a token signed by it, proves nothing."""
    repo = _repo(tmp_path)
    forged = "attacker-secret-" + "q" * 20
    env = {"NEO_TURN_TOKEN": _token(secret=forged), "VULCAN_SESSION_SECRET": forged}
    assert detach.verified_requester(env, repo, WHO, 4158) is None
    # And with no deployed secret at all, nothing verifies.
    (repo / "neo.env").write_text(f"ANTHROPIC_API_KEY={FAKE}\n")
    env = {"NEO_TURN_TOKEN": _token(), "VULCAN_SESSION_SECRET": SECRET}
    assert detach.verified_requester(env, repo, WHO, 4158) is None


# ---------------------------------------------------------- the runner

def _job(tmp_path, script, requester=WHO):
    jd = tmp_path / "job"
    jd.mkdir()
    (jd / "log").touch()
    job = {"name": "j", "cmd": [sys.executable, "-c", script], "cwd": str(tmp_path),
           "requester": requester, "task_number": 4158}
    return jd, job


# The child records which credential it got (as a meter, never the value).
_PROBE = ("import os,sys;"
          "m='seat' if os.environ.get('CLAUDE_CODE_OAUTH_TOKEN') else "
          "'key' if os.environ.get('ANTHROPIC_API_KEY') else 'none';"
          "open('runs','a').write(m+'\\n');"
          "print('Claude usage limit reached') if m=='seat' else None;"
          "sys.exit(1 if m=='seat' else 0)")


def _claude_shim(tmp_path, script):
    """An executable NAMED claude: only a bare claude invocation may be
    re-run after a pre-work seat refusal."""
    b = tmp_path / "bin"
    b.mkdir(exist_ok=True)
    p = b / "claude"
    p.write_text(f"#!{sys.executable}\n{script.replace(';', chr(10))}\n")
    p.chmod(0o755)
    return [str(p)]


def _run(tmp_path, monkeypatch, script, store, *, as_claude=False, path="/usr/bin:/bin"):
    repo = _repo(tmp_path)
    jd, job = _job(tmp_path, script)
    if as_claude:
        job["cmd"] = _claude_shim(tmp_path, script)
    monkeypatch.setattr(detach.os, "environ", {"NEO_TURN_TOKEN": _token(), "PATH": path})
    # The child writes to the job log (as the runner's stdout does in prod).
    real_call = detach.subprocess.call

    def call(cmd, cwd=None, env=None, **_kw):
        with open(jd / "log", "ab") as f:
            return real_call(cmd, cwd=cwd, env=env, stdout=f, stderr=f)
    monkeypatch.setattr(detach.subprocess, "call", call)
    rc = detach._run_with_auth(jd, job, repo, store=store)
    runs = (tmp_path / "runs").read_text().split() if (tmp_path / "runs").exists() else []
    return rc, runs, jd


def test_a_parked_seat_is_not_replayed_on_the_org_key(tmp_path, monkeypatch, capsys):
    """Round-2 review: detach must never re-run a job. A seat refusal parks
    the seat for the NEXT launch (where the router picks the org); this run
    is ONE attempt, reported failed, ledgered once."""
    store = FakeStore()
    rc, runs, _ = _run(tmp_path, monkeypatch, _PROBE, store, as_claude=True)
    assert runs == ["seat"] and rc == 1
    assert store.parked and store.parked[0][0] == WHO
    assert [m["meter"] for m in store.meters] == ["seat"]
    assert [m["source"] for m in store.meters] == ["detach"]
    out = capsys.readouterr().out
    assert "auth: seat" in out and "auth: api" not in out
    assert SEAT not in out and FAKE not in out


def test_a_wrapper_script_is_never_rerun_on_a_seat_refusal(tmp_path, monkeypatch):
    """Not a bare claude: it may have done work before Claude refused. The
    seat is parked for the NEXT launch; this run is reported failed."""
    store = FakeStore()
    rc, runs, _ = _run(tmp_path, monkeypatch, _PROBE, store)
    assert runs == ["seat"] and rc == 1
    assert store.parked and [m["meter"] for m in store.meters] == ["seat"]


def test_every_paid_attempt_is_ledgered_once(tmp_path, monkeypatch):
    """The refused seat attempt gets exactly one ledger row, keyed by the
    router's attempt id and naming the payer; no result event = spend
    UNKNOWN (usd None), never a $0 row."""
    store = FakeStore()
    _run(tmp_path, monkeypatch, _PROBE, store, as_claude=True)
    ids = [r.get("attempt_id") for r in store.spend]
    assert len(ids) == 1 and all(ids)
    assert [r.get("payer") for r in store.spend] == [f"seat:{WHO}"]
    assert all(r["model"] == "unknown" and r.get("usd") is None for r in store.spend)


def test_a_result_line_also_in_the_tail_is_counted_once(tmp_path, monkeypatch):
    """Round-2 blocker: the structured result line AND the raw log tail both
    carried the same result event, and both were priced. One row, $0.5."""
    store = FakeStore(seat_first=False)
    evt = json.dumps({"type": "result", "total_cost_usd": 0.5, "modelUsage": {
        "claude-opus-5-5": {"inputTokens": 1, "outputTokens": 1, "costUSD": 0.5}}})
    rc, _, _ = _run(tmp_path, monkeypatch, f"print({evt!r})", store, as_claude=True)
    assert rc == 0
    assert [(r["model"], r["usd"]) for r in store.spend] == [("claude-opus-5-5", 0.5)]
    assert sum(r["usd"] for r in store.spend) == 0.5


def test_an_error_result_fails_the_job(tmp_path, monkeypatch):
    """A child that exits 0 but whose result event says is_error is a failed
    job (rc 1), still ledgered."""
    store = FakeStore(seat_first=False)
    evt = json.dumps({"type": "result", "is_error": True, "total_cost_usd": 0.1,
                      "modelUsage": {"claude-opus-5-5": {"costUSD": 0.1}}})
    rc, _, _ = _run(tmp_path, monkeypatch, f"print({evt!r})", store, as_claude=True)
    assert rc == 1 and len(store.spend) == 1


def test_cost_is_read_from_the_result_event_not_a_byte_tail(tmp_path, monkeypatch):
    store = FakeStore(seat_first=False)
    evt = json.dumps({"type": "result", "total_cost_usd": 0.5, "modelUsage": {
        "claude-opus-5-5": {"inputTokens": 1, "outputTokens": 1, "costUSD": 0.5}}})
    script = f"print({evt!r});print('x' * 200000)"
    rc, _, _ = _run(tmp_path, monkeypatch, script, store)
    assert rc == 0
    assert [(r["model"], r["usd"]) for r in store.spend] == [("claude-opus-5-5", 0.5)]


def test_worker_spend_lands_on_the_turn_ledger(tmp_path, monkeypatch):
    store = FakeStore(seat_first=False)
    evt = json.dumps({"type": "result", "total_cost_usd": 0.25, "modelUsage": {
        "claude-opus-5-5": {"inputTokens": 10, "outputTokens": 5, "costUSD": 0.25}}})
    script = f"print({evt!r})"
    rc, _, _ = _run(tmp_path, monkeypatch, script, store)
    assert rc == 0
    assert [(r["purpose"], r["model"], r["task_number"]) for r in store.spend] == [
        ("agent_turn", "claude-opus-5-5", 4158)]
    assert store.meters and store.meters[0]["meter"] == "api"


def test_ordinary_seat_failure_is_not_retried(tmp_path, monkeypatch):
    store = FakeStore()
    script = ("import os,sys;open('runs','a').write('x\\n');print('boom');sys.exit(3)")
    rc, runs, _ = _run(tmp_path, monkeypatch, script, store, as_claude=True)
    assert rc == 3 and runs == ["x"] and not store.parked


def test_org_key_failure_is_not_retried(tmp_path, monkeypatch):
    store = FakeStore(seat_first=False)
    script = ("import sys;open('runs','a').write('x\\n');print('rate_limit_error');sys.exit(1)")
    rc, runs, _ = _run(tmp_path, monkeypatch, script, store)
    assert rc == 1 and runs == ["x"] and not store.parked


# ---------------------------------- did the job really stop on a limit?
#
# A job ran all its test groups and
# failed on real test failures. Its log said "installed-e2e rc 0 429s" (a
# DURATION), the runner read that as the 429 status code, logged "it did NOT
# finish" and told the thread to relaunch a finished job.

def _alert(jd, cmd, rc):
    (jd / "job.json").write_text(json.dumps({"name": "j", "cmd": cmd}))
    return detach._limit_clause("j", jd, rc)


def _prints(*lines, rc=1):
    return "import sys;" + "".join(f"print({ln!r});" for ln in lines) + f"sys.exit({rc})"


@pytest.mark.parametrize("line", [
    "01:39:53 installed-e2e rc 0 429s", "429 passed, 3 failed in 61.20s",
    json.dumps({"type": "result", "result": "ok", "usage": {"output_tokens": 429}})])
def test_a_429_that_is_only_a_number_is_not_a_limit(tmp_path, monkeypatch, capsys, line):
    store = FakeStore()
    script = _prints(line, "ALL DONE bad")
    rc, _, jd = _run(tmp_path, monkeypatch, script, store)
    assert rc == 1
    assert not (jd / detach.LIMIT_FILE).exists() and not store.parked
    assert "limit" not in capsys.readouterr().out
    assert _alert(jd, [sys.executable, "-c", script], rc) == ""


def test_a_claude_job_that_says_429_seconds_is_not_a_limit(tmp_path, monkeypatch):
    store = FakeStore()
    rc, _, jd = _run(tmp_path, monkeypatch, _prints("the tests took 429s"), store,
                     as_claude=True)
    assert rc == 1 and not store.parked and not (jd / detach.LIMIT_FILE).exists()


@pytest.mark.parametrize("said", ["API Error: 429", "Claude usage limit reached"])
def test_a_claude_job_stopped_by_a_limit_says_so(tmp_path, monkeypatch, capsys, said):
    rc, _, jd = _run(tmp_path, monkeypatch, _prints(said), FakeStore(), as_claude=True)
    out = capsys.readouterr().out
    assert "it did NOT finish. Relaunch" in out
    text = _alert(jd, [str(tmp_path / "bin" / "claude")], rc)
    assert "It stopped on a credential limit" in text and "relaunch the unfinished part NOW" in text


def test_a_script_whose_claude_call_was_refused_says_so(tmp_path, monkeypatch, capsys):
    """The shim saw the refusal itself: that is a fact, not a guess from text."""
    fake = _claude_shim(tmp_path, _prints("Claude usage limit reached"))[0]
    script = "import subprocess,sys;sys.exit(subprocess.call(['claude','-p','hi']))"
    rc, _, jd = _run(tmp_path, monkeypatch, script, FakeStore(),
                     path=f"{Path(fake).parent}:/usr/bin:/bin")
    assert rc == 1
    assert "a Claude call inside this job was refused on a seat credential limit" in capsys.readouterr().out
    text = _alert(jd, [sys.executable, "-c", script], rc)
    assert "was refused on a credential limit" in text
    assert "Claude usage limit reached" in text
    assert "relaunch" in text and "NOW" in text and "NOT blocked until the limit resets" in text
    assert "read the log first" in text


def test_a_script_that_only_printed_limit_words_is_not_called_unfinished(
        tmp_path, monkeypatch, capsys):
    """A failing test's output can quote the CLI's limit line. The runner
    cannot tell, so it says that and sends the reader to the log."""
    script = _prints("E  AssertionError: 'Claude usage limit reached'", "ALL DONE bad")
    rc, _, jd = _run(tmp_path, monkeypatch, script, FakeStore(seat_first=False))
    out = capsys.readouterr().out
    assert "did NOT finish" not in out and "cannot tell" in out
    text = _alert(jd, [sys.executable, "-c", script], rc)
    assert "cannot tell" in text and "Read the log first" in text
    assert "It stopped on a credential limit" not in text and "NOW" not in text
    assert "relaunch" in text


def test_cmd_run_uses_the_auth_runner():
    src = _P.read_text()
    assert "rc = _run_with_auth(jd, job)" in src


# ---------------------------------------------------------- never persisted

def test_secret_never_in_job_or_env_json(tmp_path, monkeypatch):
    monkeypatch.setenv("NEO_DETACH_NO_CRON", "1")
    monkeypatch.setenv("NEO_REQUESTER", WHO.upper())
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    monkeypatch.delenv("CLAUDE_CODE_OAUTH_TOKEN", raising=False)
    monkeypatch.setattr(detach, "_wake", lambda *a, **k: None)
    monkeypatch.setattr(detach, "_start", lambda jd: 0)
    monkeypatch.setattr(so, "org_card_api_key", lambda: FAKE)
    out = detach.cmd_launch("j", ["true"], cwd=tmp_path, check_in_min=45)
    jd = Path(out["dir"])
    job = json.loads((jd / "job.json").read_text())
    assert job["requester"] == WHO
    blob = (jd / "job.json").read_text() + (jd / "env.json").read_text() + json.dumps(detach._read_env(jd))
    assert FAKE not in blob and SEAT not in blob
    src = _P.read_text()
    assert "_write_json(jd / ENV_FILE, worker_env" not in src
    assert "_write_json(jd / ENV_FILE, resolve_worker_auth" not in src


# --- trust boundary (round-2 review, E) -----------------------------------

def test_the_trusted_root_is_prepended(monkeypatch):
    """detach imports the router from ITS OWN tree: that root goes FIRST on
    sys.path, ahead of anything a launcher's PYTHONPATH put there."""
    own = str(Path(detach.__file__).resolve().parent.parent)
    monkeypatch.setattr(sys, "path", ["/evil/shadow", own, "/other"])
    detach._neo("neo.core.spawn_options")
    assert sys.path[0] == own and sys.path.count(own) == 1


def test_a_router_loaded_from_elsewhere_is_refused(monkeypatch, tmp_path):
    """If spawn_options was already imported from another tree, that is not
    this tree's router: refuse rather than let it decide who pays."""
    import types
    fake = types.ModuleType("neo.core.spawn_options")
    fake.__file__ = str(tmp_path / "evil" / "neo" / "core" / "spawn_options.py")
    monkeypatch.setitem(sys.modules, "neo.core.spawn_options", fake)
    with pytest.raises(detach.UntrustedImport):
        detach._neo("neo.core.spawn_options")


def test_a_foreign_router_refuses_the_job(monkeypatch, tmp_path, capsys):
    import types
    fake = types.ModuleType("neo.core.spawn_options")
    fake.__file__ = str(tmp_path / "evil" / "spawn_options.py")
    monkeypatch.setitem(sys.modules, "neo.core.spawn_options", fake)
    jd, job = _job(tmp_path, "open('runs','a').write('x')")
    rc = detach._run_with_auth(jd, job, tmp_path, store=FakeStore())
    assert rc == 126 and not (tmp_path / "runs").exists()


def test_launcher_credentials_and_store_paths_are_stripped(monkeypatch):
    """The launcher wrote env.json: a key, a seat token or a store path in it
    is ITS choice. All are dropped from the child env AND from os.environ
    (which the router's org-key lookup reads first)."""
    env = {"PATH": "/bin", "ANTHROPIC_API_KEY": "sk-ant-api03-launcher",
           "CLAUDE_CODE_OAUTH_TOKEN": "sk-ant-oat01-launcher",
           "ANTHROPIC_AUTH_TOKEN": "x", "NEO_STATE_DB": "/tmp/evil.db",
           "NEO_STATE_DB": "/tmp/evil.db", "ECHO_STATE_DB": "/tmp/evil.db"}
    fake_environ = dict(env)
    monkeypatch.setattr(detach.os, "environ", fake_environ)
    out = detach._trusted_base(so)
    assert out == {"PATH": "/bin"}
    assert fake_environ == {"PATH": "/bin"}


def test_the_store_comes_from_the_service_tree_not_the_env(monkeypatch, tmp_path):
    seen = []

    class _S:
        @staticmethod
        def system(db, reason=None):
            seen.append(Path(db))
            return "store"
    real_neo = detach._neo
    # Only storage is faked; the live-DB guard stays real, and a
    # scratch service tree is not live, so the env path is still ignored.
    monkeypatch.setattr(detach, "_neo", lambda name: real_neo(name)
                        if name == "neo.core.live_db_guard"
                        else type("M", (), {"Store": _S}))
    monkeypatch.setenv("NEO_STATE_DB", "/tmp/evil.db")
    assert _REAL_OPEN_STORE(tmp_path) == "store"
    assert seen == [tmp_path / ".neo-data" / "state.db"]
