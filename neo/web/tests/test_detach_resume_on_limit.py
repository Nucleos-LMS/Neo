"""A detached worker FINISHES its call when a credential runs out.

Avery: a worker that hit its seat's spend limit died with the work
half done, and the thread had to relaunch it by hand. The job's ``claude``
shim now supervises each print-mode call: on a limited failure it settles
that attempt (parking the seat), asks the router again for the same verified
requester, and RESUMES the same session on a different authorized meter.
Never the same meter twice on one call, at most HOP_MAX hops, never under
seat_only, never the whole job command again.

These run the real runner, the real shim (in-process, so the test's store
is the one it routes with) and a fake CLI that behaves like the real one:
it writes a transcript for its session, prints the CLI's spend-limit line
on a seat that ran out, and succeeds when resumed on the org key.
"""
import importlib.util
import json
import os
import sys
import uuid
from pathlib import Path

import pytest

_HERE = Path(__file__).resolve().parent
_spec = importlib.util.spec_from_file_location("detach_auth_tests_resume",
                                               _HERE / "test_detach_worker_auth.py")
base = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(base)
detach, so = base.detach, base.so
WHO, SEAT, FAKE = base.WHO, base.SEAT, base.FAKE

sys.path.insert(0, str(_HERE.parents[2]))
from neo.core import job_cost  # noqa: E402

MODEL = "claude-sonnet-5-5"
LIMIT_LINE = "You've hit your monthly spend limit. Your limit resets 8:20pm (UTC)."

# The fake real CLI. Its meter is whichever credential the env carries.
#  FAKE_LIMIT        comma list of meters that are out of allowance
#  FAKE_EARLY_LIMIT  "1": the limit hits before any session is written
# It appends {"meter", "argv"} to PROBE_DIR/calls, and writes a transcript
# for its session id (tagged, given or resumed) under the config dir.
_CLI = r'''
import json, os, sys, datetime
a = sys.argv[1:]
meter = "seat" if os.environ.get("CLAUDE_CODE_OAUTH_TOKEN") else ("api" if os.environ.get("ANTHROPIC_API_KEY") else "none")
key = (os.environ.get("ANTHROPIC_API_KEY") or "")[-4:]
open(os.path.join(os.environ["PROBE_DIR"], "calls"), "a").write(json.dumps({"meter": meter, "key": key, "argv": a}) + "\n")
sid = None
for i, x in enumerate(a):
    if x in ("--session-id", "--resume") and i + 1 < len(a):
        sid = a[i + 1]
limited = meter in (os.environ.get("FAKE_LIMIT") or "").split(",")
cfg = os.environ.get("CLAUDE_CONFIG_DIR") or os.path.join(os.environ["HOME"], ".claude")
def say(mid):
    d = os.path.join(cfg, "projects", "-fake-cwd")
    os.makedirs(d, exist_ok=True)
    ts = datetime.datetime.now(datetime.timezone.utc).isoformat().replace("+00:00", "Z")
    with open(os.path.join(d, sid + ".jsonl"), "a") as f:
        f.write(json.dumps({"type": "user", "timestamp": ts, "sessionId": sid,
                            "message": {"role": "user", "content": a[-1]}}) + "\n")
        f.write(json.dumps({"type": "assistant", "timestamp": ts, "sessionId": sid,
                            "message": {"id": mid, "model": "claude-sonnet-5-5",
                                        "usage": {"input_tokens": 1000, "output_tokens": 100},
                                        "content": [{"type": "text", "text": "working"}]}}) + "\n")
if os.environ.get("FAKE_FAIL") == "1":
    print(json.dumps({"type": "result", "is_error": True, "session_id": sid,
                      "result": "Error: tool crashed", "total_cost_usd": 0}))
    sys.exit(1)
if limited:
    if sid and os.environ.get("FAKE_EARLY_LIMIT") != "1":
        say("m-" + meter + "-" + str(len(open(os.path.join(os.environ["PROBE_DIR"], "calls")).readlines())))
    print(json.dumps({"type": "result", "is_error": True, "session_id": sid,
                      "result": "You've hit your monthly spend limit. Your limit resets 8:20pm (UTC).",
                      "total_cost_usd": 0}))
    sys.exit(1)
say("m-" + meter + "-done")
open(os.path.join(os.environ["PROBE_DIR"], "work"), "a").write("finished\n")
print(json.dumps({"type": "result", "is_error": False, "session_id": sid, "result": "all done",
                  "total_cost_usd": 0.01}))
sys.exit(0)
'''


@pytest.fixture(autouse=True)
def _iso(monkeypatch, tmp_path):
    monkeypatch.setattr(so, "org_card_api_key", lambda: "")
    monkeypatch.setattr(so, "billing_policy", lambda store=None: so.POLICY_SEAT_THEN_KEY)
    monkeypatch.setattr(so, "_service_root", lambda: tmp_path)
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    monkeypatch.setattr(detach, "_stdin_bytes", lambda args: None)


def _run(tmp_path, monkeypatch, cmd=("claude", "-p", "--output-format", "json",
                                     "--model", MODEL, "--permission-mode",
                                     "bypassPermissions", "build the thing"),
         *, store=None, fake=None, script_env=None):
    repo = base._repo(tmp_path)
    realbin = tmp_path / "realbin"
    realbin.mkdir(exist_ok=True)
    cli = realbin / "claude"
    cli.write_text(f"#!{sys.executable}\n{_CLI}")
    cli.chmod(0o755)
    jd = tmp_path / "job"
    jd.mkdir()
    (jd / "log").touch()
    home = tmp_path / "home"
    home.mkdir(exist_ok=True)
    token = base._token()
    job = {"name": "j", "cmd": list(cmd), "cwd": str(tmp_path), "requester": WHO,
           "task_number": 4158}
    (jd / "job.json").write_text(json.dumps(job))
    (jd / "env.json").write_text(json.dumps({"NEO_TURN_TOKEN": token}))
    env = {"PATH": f"{realbin}:/usr/bin:/bin", "PROBE_DIR": str(tmp_path), "HOME": str(home),
           "NEO_TURN_TOKEN": token}
    env.update(fake or {})
    monkeypatch.setattr(detach.os, "environ", env)
    store = store if store is not None else base.FakeStore()
    # The shim routes with the trusted tree's store: this test's.
    monkeypatch.setattr(detach, "REPO", repo)
    monkeypatch.setattr(detach, "_open_store", lambda repo=None: store)

    def call(c, cwd=None, env=None, **_kw):
        # The job's bare ``claude``: the shim, in-process, as its PATH would
        # resolve it (the shim FILE sets the job dir).
        assert c[0] == "claude"
        saved = dict(os.environ)
        os.environ.clear()
        os.environ.update(env, **{detach.SHIM_JOB_ENV: str(jd)})
        os.environ.update(script_env or {})   # what the job's script exported
        o1, o2 = os.dup(1), os.dup(2)
        # stdout and stderr both land in the job log, as under the runner.
        with open(jd / "log", "ab") as f1, open(jd / "log", "ab") as f2:
            os.dup2(f1.fileno(), 1)
            os.dup2(f2.fileno(), 2)
            try:
                return detach.cmd_shim(list(c[1:]))
            finally:
                os.dup2(o1, 1)
                os.dup2(o2, 2)
                os.close(o1)
                os.close(o2)
                os.environ.clear()
                os.environ.update(saved)
    monkeypatch.setattr(detach.subprocess, "call", call)
    rc = detach._run_with_auth(jd, job, repo, store=store)
    calls = [json.loads(x) for x in (tmp_path / "calls").read_text().splitlines()] \
        if (tmp_path / "calls").exists() else []
    return rc, jd, store, calls, (jd / "log").read_text()


def _sid(argv):
    for i, x in enumerate(argv):
        if x in ("--session-id", "--resume"):
            return argv[i + 1]
    return None


def test_a_seat_limit_resumes_the_same_session_on_the_org_key(tmp_path, monkeypatch):
    rc, jd, store, calls, out = _run(tmp_path, monkeypatch, fake={"FAKE_LIMIT": "seat"})
    assert rc == 0
    assert [c["meter"] for c in calls] == ["seat", "api"]
    first, second = calls[0]["argv"], calls[1]["argv"]
    sid = _sid(first)
    assert second[:3] == ["-p", "--resume", sid], "the SAME session, resumed"
    assert second[-1] == detach.CONTINUE_PROMPT and "build the thing" not in second
    for flag, val in (("--output-format", "json"), ("--model", MODEL),
                      ("--permission-mode", "bypassPermissions")):
        assert second[second.index(flag) + 1] == val
    assert (tmp_path / "work").read_text() == "finished\n"
    # The seat that ran out is parked; each attempt is one ledger row.
    assert store.parked and store.parked[0][0] == WHO
    assert [r["meter"] for r in store.meters] == ["seat", "api"]
    assert len(store.spend) == 2 and all(r["model"] == MODEL for r in store.spend)
    # The job's output is the resumed call's answer only.
    assert '"all done"' in out and "spend limit" not in out, \
        "the limited attempt's error result must not reach the job's parser"
    log = (jd / "log").read_text()
    assert f"=== auth: resumed on api after seat credential limit (session {sid})" in log
    assert not (jd / detach.LIMIT_FILE).exists()
    # cost.json still covers the whole job.
    assert json.loads((jd / "cost.json").read_text())["messages"] == 2
    assert SEAT not in log and FAKE not in log


def test_a_limit_before_any_session_reruns_once(tmp_path, monkeypatch):
    rc, jd, store, calls, _ = _run(tmp_path, monkeypatch,
                                   fake={"FAKE_LIMIT": "seat", "FAKE_EARLY_LIMIT": "1"})
    assert rc == 0
    assert [c["meter"] for c in calls] == ["seat", "api"]
    assert calls[1]["argv"] == calls[0]["argv"], "a plain re-run, nothing to resume"
    assert "--resume" not in calls[1]["argv"]
    assert (tmp_path / "work").read_text() == "finished\n"
    assert "re-ran on api after seat credential limit" in (jd / "log").read_text()
    assert [r["meter"] for r in store.meters] == ["seat", "api"]


def test_both_meters_out_fails_cleanly_and_says_so(tmp_path, monkeypatch, capsys):
    rc, jd, store, calls, out = _run(tmp_path, monkeypatch, fake={"FAKE_LIMIT": "seat,api"})
    assert rc == 1
    assert [c["meter"] for c in calls] == ["seat", "api"], "never the same meter twice"
    lim = json.loads((jd / detach.LIMIT_FILE).read_text())
    assert lim["meter"] == "api" and "spend limit" in lim["said"]
    log = (jd / "log").read_text()
    assert "=== limit: the api credential ran out" in log
    runner = capsys.readouterr().out   # the runner's stdout IS the log in prod
    assert "=== limit: the job stopped on a api credential limit" in runner
    assert "it did NOT finish. Relaunch the unfinished part now." in runner
    text = detach._done_text("j", jd, 1)
    assert "credential limit" in text and "NOT blocked until the limit resets" in text
    assert "relaunch the unfinished part NOW" in text and " launch j " in text
    assert len(store.spend) == 2, "each attempt ledgered once"
    assert '"is_error": true' in out, "the last error still reaches the job"


def test_an_ordinary_failure_never_hops(tmp_path, monkeypatch):
    rc, jd, store, calls, _ = _run(tmp_path, monkeypatch, fake={"FAKE_FAIL": "1"})
    assert rc == 1 and [c["meter"] for c in calls] == ["seat"]
    assert not store.parked and not (jd / detach.LIMIT_FILE).exists()


def test_a_key_the_script_exported_never_pays_the_hop(tmp_path, monkeypatch):
    rogue = "sk-ant-api03-" + "r" * 16 + "ROGU"
    rc, jd, store, calls, log = _run(tmp_path, monkeypatch, fake={"FAKE_LIMIT": "seat"},
                                     script_env={"ANTHROPIC_API_KEY": rogue})
    assert rc == 0 and [c["meter"] for c in calls] == ["seat", "api"]
    assert calls[1]["key"] == FAKE[-4:], "the org key comes from the service, not the job"
    assert rogue not in log


def test_seat_only_never_hops(tmp_path, monkeypatch):
    monkeypatch.setattr(so, "billing_policy", lambda store=None: so.POLICY_SEAT_ONLY)
    monkeypatch.setattr(so, "seal_env", lambda env, *a, **k: dict(env))
    rc, jd, store, calls, _ = _run(tmp_path, monkeypatch, fake={"FAKE_LIMIT": "seat"})
    assert rc == 1
    assert [c["meter"] for c in calls] == ["seat"]
    assert store.parked
    lim = json.loads((jd / detach.LIMIT_FILE).read_text())
    assert lim["meter"] == "seat" and so.REFUSE_SEAT_REQUIRED in lim["why"]
    assert len(store.spend) == 1


def test_no_verified_requester_never_hops(tmp_path, monkeypatch):
    # The shim proves the requester itself (job dir token); unproven = no hop.
    real = detach.verified_requester
    monkeypatch.setattr(detach, "verified_requester",
                        lambda env, *a, **k: None if "PATH" not in env else real(env, *a, **k))
    rc, jd, store, calls, _ = _run(tmp_path, monkeypatch, fake={"FAKE_LIMIT": "seat"})
    assert rc == 1 and [c["meter"] for c in calls] == ["seat"]
    # The runner settled it as before: one row, seat parked.
    assert store.parked and len(store.spend) == 1


def test_hops_are_bounded(tmp_path, monkeypatch):
    monkeypatch.setattr(detach, "HOP_MAX", 0)
    rc, jd, store, calls, _ = _run(tmp_path, monkeypatch, fake={"FAKE_LIMIT": "seat"})
    assert rc == 1 and [c["meter"] for c in calls] == ["seat"]
    assert "already moved 0 time(s)" in json.loads((jd / detach.LIMIT_FILE).read_text())["why"]


def test_a_successful_call_is_untouched(tmp_path, monkeypatch):
    rc, jd, store, calls, out = _run(tmp_path, monkeypatch)
    assert rc == 0 and [c["meter"] for c in calls] == ["seat"]
    assert len(store.spend) == 1 and not store.parked
    assert "=== auth: resumed" not in (jd / "log").read_text()
    assert not job_cost.read_settled(jd), "the runner settles an ordinary call"


def test_a_later_call_in_the_same_job_starts_on_the_rerouted_meter(tmp_path, monkeypatch):
    script = "claude -p --output-format json one\nclaude -p --output-format json two\n"
    # Two bare claude calls from one job: run each through the in-process shim.
    rc, jd, store, calls, _ = _run(
        tmp_path, monkeypatch, cmd=("claude", "-p", "--output-format", "json", "one"),
        fake={"FAKE_LIMIT": "seat"})
    assert [c["meter"] for c in calls] == ["seat", "api"]
    assert (jd / detach.REROUTED_FILE).exists()
    # The second call of that job: the router says api (seat parked), so it
    # starts there instead of failing on the seat first.
    env = dict(os.environ)
    os.environ[detach.SHIM_JOB_ENV] = str(jd)
    pinned = so.auth_env({"PATH": env["PATH"], "HOME": env["HOME"], "PROBE_DIR": str(tmp_path)},
                         WHO, base.FakeStore())
    for k, v in detach._pin_routed_env(jd, pinned.env, so).items():
        os.environ[k] = v
    os.environ["PATH"] = f"{tmp_path / 'realbin'}:/usr/bin:/bin"
    o1 = os.dup(1)
    with open(tmp_path / "stdout2", "wb") as f:
        os.dup2(f.fileno(), 1)
        try:
            rc2 = detach.cmd_shim(["-p", "--output-format", "json", "two"])
        finally:
            os.dup2(o1, 1)
            os.close(o1)
    calls = [json.loads(x) for x in (tmp_path / "calls").read_text().splitlines()]
    assert rc2 == 0 and [c["meter"] for c in calls] == ["seat", "api", "api"]
    # ...and that call is ledgered on the meter that ran it, by the shim.
    assert [m["meter"] for m in store.meters] == ["seat", "api", "api"]
    del script


# ----------------------------------------------------------- resume_args

def test_resume_args_keeps_settings_and_drops_the_prompt():
    sid = str(uuid.uuid4())
    args = ["--session-id", sid, "-p", "--model=claude-opus-5-5", "--output-format",
            "stream-json", "--verbose", "--allowedTools", "Bash", "Edit",
            "--add-dir", "/w", "--input-format", "text", "--max-turns", "40",
            "--fork-session", "original prompt"]
    out = detach.resume_args(args, sid)
    assert out[:3] == ["-p", "--resume", sid]
    assert out[-2:] == ["--", detach.CONTINUE_PROMPT]
    mid = out[3:-2]
    assert mid == ["--model=claude-opus-5-5", "--output-format", "stream-json", "--verbose",
                   "--allowedTools", "Bash", "Edit", "--add-dir", "/w", "--max-turns", "40"]
    assert "original prompt" not in out and "--fork-session" not in out
    assert out.count(sid) == 1 and "--input-format" not in out


def test_resume_args_drops_everything_after_double_dash():
    sid = str(uuid.uuid4())
    out = detach.resume_args(["-p", "--model", "m", "--", "--model", "evil"], sid)
    assert out == ["-p", "--resume", sid, "--model", "m", "--", detach.CONTINUE_PROMPT]
