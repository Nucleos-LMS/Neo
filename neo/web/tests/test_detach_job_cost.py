"""A detached job's Claude cost, recorded honestly.

The job's ``claude`` shim tags each print-mode session with ``--session-id``
(never a second session flag), records it in the job dir, and the runner
prices those sessions from the CLI's own transcripts when the job ends: the
job's ledger rows, once, and ``<jobdir>/cost.json`` for the worker tile.
Everything here is FAIL OPEN: no accounting error may change a job's exit
code, its auth, its DONE marker or its wake.

These run the real runner and the real shim against a fake CLI that writes
a transcript the way the real one does (usage per assistant message,
repeated per content block under one message id).
"""
import importlib.util
import json
import os
import sys
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path

import pytest

_HERE = Path(__file__).resolve().parent
_spec = importlib.util.spec_from_file_location("detach_auth_tests_cost", _HERE / "test_detach_worker_auth.py")
base = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(base)
detach, so = base.detach, base.so
WHO, SEAT, FAKE = base.WHO, base.SEAT, base.FAKE

sys.path.insert(0, str(_HERE.parents[2]))
from neo.core import job_cost, model_prices, task_workers  # noqa: E402

MODEL = "claude-sonnet-5-5"
SECRET_TEXT = "CANARY-TRANSCRIPT-TEXT-SHOULD-NEVER-BE-COPIED"

# The fake "real" CLI. Writes argv to PROBE_DIR/argv; writes a transcript for
# the session id it was given (--session-id or --resume), into the config dir
# the real CLI would use. Two assistant messages: m1 streamed as two records
# (same id, same usage), m2 once. FAKE_RESULT=1 also prints a result line
# with a price, like --output-format json would.
_CLI = r'''
import json, os, sys, time, datetime
a = sys.argv[1:]
open(os.path.join(os.environ["PROBE_DIR"], "argv"), "a").write(json.dumps(a) + "\n")
sid = None
for i, x in enumerate(a):
    if x in ("--session-id", "--resume", "-r") and i + 1 < len(a):
        sid = a[i + 1]
cfg = os.environ.get("CLAUDE_CONFIG_DIR") or os.path.join(os.environ["HOME"], ".claude")
model = os.environ.get("FAKE_MODEL", "claude-sonnet-5-5")
if sid and os.environ.get("FAKE_NO_TRANSCRIPT") != "1":
    d = os.path.join(cfg, "projects", "-fake-cwd")
    os.makedirs(d, exist_ok=True)
    ts = datetime.datetime.now(datetime.timezone.utc).isoformat().replace("+00:00", "Z")
    u1 = {"input_tokens": 1000, "output_tokens": 500, "cache_read_input_tokens": 2000,
          "cache_creation_input_tokens": 400,
          "cache_creation": {"ephemeral_5m_input_tokens": 300, "ephemeral_1h_input_tokens": 100}}
    u2 = {"input_tokens": 10, "output_tokens": 20}
    tag = os.environ.get("FAKE_TAG", "")
    with open(os.path.join(d, sid + ".jsonl"), "a") as f:
        for mid, u in (("m1" + tag, u1), ("m1" + tag, u1), ("m2" + tag, u2)):
            f.write(json.dumps({"type": "assistant", "timestamp": ts, "sessionId": sid,
                                "message": {"id": mid, "model": model, "usage": u,
                                            "content": [{"type": "text", "text": "CANARY-TRANSCRIPT-TEXT-SHOULD-NEVER-BE-COPIED"}]}}) + "\n")
if os.environ.get("FAKE_RESULT") == "1":
    print(json.dumps({"type": "result", "is_error": False, "total_cost_usd": 9.99,
                      "modelUsage": {model: {"inputTokens": 1, "outputTokens": 1, "costUSD": 9.99}}}))
sys.exit(int(os.environ.get("FAKE_RC", "0")))
'''


def _expected_session_usd(model=MODEL):
    inp, out, cache = model_prices.rate_for(model)
    m1 = (1000 * inp + 500 * out + 2000 * cache + 300 * inp * 1.25 + 100 * inp * 2.0) / 1e6
    m2 = (10 * inp + 20 * out) / 1e6
    return m1 + m2


@pytest.fixture(autouse=True)
def _iso(monkeypatch, tmp_path):
    monkeypatch.setattr(so, "org_card_api_key", lambda: "")
    monkeypatch.setattr(so, "billing_policy", lambda store=None: so.POLICY_SEAT_THEN_KEY)
    monkeypatch.setattr(so, "_service_root", lambda: tmp_path)
    monkeypatch.setattr(detach, "_open_store", lambda repo=None: None)
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)


def _realbin(tmp_path) -> Path:
    d = tmp_path / "realbin"
    d.mkdir(exist_ok=True)
    p = d / "claude"
    p.write_text(f"#!{sys.executable}\n{_CLI}")
    p.chmod(0o755)
    return d


def _guarded(argv):
    """``argv`` without the send guards, which every launch must carry, and
    without the flag that keeps the owner's own connectors out of a job."""
    given = json.loads(argv[1])
    assert argv[0] == "--settings" and given["disableAllHooks"] is False
    assert "pretooluse_email_send.sh" in argv[1] and "pretooluse_shared_post.sh" in argv[1]
    assert argv[2] == "--strict-mcp-config"
    return argv[3:]


def _run(tmp_path, monkeypatch, cmd, *, store=None, extra_env=None, name="j"):
    repo = base._repo(tmp_path)
    realbin = _realbin(tmp_path)
    jd = tmp_path / name
    jd.mkdir()
    (jd / "log").touch()
    home = tmp_path / "home"
    home.mkdir(exist_ok=True)
    job = {"name": name, "cmd": cmd, "cwd": str(tmp_path), "requester": WHO, "task_number": 4158}
    env = {"PATH": f"{realbin}:/usr/bin:/bin", "PROBE_DIR": str(tmp_path), "HOME": str(home),
           "NEO_TURN_TOKEN": base._token()}
    env.update(extra_env or {})
    monkeypatch.setattr(detach.os, "environ", env)
    real_call = detach.subprocess.call

    def call(c, cwd=None, env=None, **_kw):
        with open(jd / "log", "ab") as f:
            return real_call(c, cwd=cwd, env=env, stdout=f, stderr=f)
    monkeypatch.setattr(detach.subprocess, "call", call)
    store = store if store is not None else base.FakeStore()
    rc = detach._run_with_auth(jd, job, repo, store=store)
    argv = [json.loads(x) for x in (tmp_path / "argv").read_text().splitlines()] \
        if (tmp_path / "argv").exists() else []
    return rc, jd, store, argv


def _task_usd(store):
    return sum(float(r.get("task_usd") or 0) for r in store.spend)


# ------------------------------------------------------------ tagging rules

@pytest.mark.parametrize("args", [
    ["-p", "hi"], ["--print", "hi"], ["-p", "--model", "x", "hi"], ["--output-format", "json", "-p", "q"],
])
def test_a_plain_print_run_gets_one_session_id(args):
    out, rec = job_cost.tag_args(args)
    assert out[:2] == ["--session-id", rec["id"]] and out[2:] == args
    assert rec["mode"] == "tagged"
    assert out.count("--session-id") == 1


SID = str(uuid.uuid4())  # per run: no fixed id in shipped code


@pytest.mark.parametrize("args,mode", [
    (["-p", "--session-id", SID, "hi"], "given"),
    (["-p", f"--session-id={SID}", "hi"], "given"),
    (["-p", "--resume", SID, "hi"], "resumed"),
    (["-p", "-r", SID, "hi"], "resumed"),
    (["-pr", SID, "hi"], "resumed"),
    (["-p", "--continue", "hi"], "untracked"),
    (["-p", "-c", "hi"], "untracked"),
    (["-pc", "hi"], "untracked"),
    (["-p", "--resume", "hi"], "untracked"),          # picker form: no knowable id
    (["-p", "--resume", SID, "--fork-session", "hi"], "untracked"),
    (["-p", "--no-session-persistence", "hi"], "untracked"),
])
def test_never_a_second_session_flag(args, mode):
    out, rec = job_cost.tag_args(args)
    assert out == args, "a launch that names its own session must be passed through untouched"
    assert rec["mode"] == mode


@pytest.mark.parametrize("args", [
    ["--version"], ["mcp", "list"], ["update"], ["doctor"], ["hi"], [], ["-p", "--help"],
])
def test_not_a_print_session_is_not_touched_or_recorded(args):
    assert job_cost.tag_args(args) == (args, None)


# ------------------------------------------------- real runner, real shim

def test_a_plain_claude_job_prices_its_session_and_settles_once(tmp_path, monkeypatch):
    rc, jd, store, argv = _run(tmp_path, monkeypatch, ["claude", "-p", "hi"])
    argv[0][2:5] = _guarded(argv[0][2:5])
    assert rc == 0
    assert len(argv) == 1 and argv[0][0] == "--session-id" and argv[0][2:] == ["-p", "hi"]
    want = _expected_session_usd()
    c = json.loads((jd / "cost.json").read_text())
    assert c["usd"] == pytest.approx(want, abs=1e-6)
    assert c["complete"] is True and c["sessions"] == 1 and c["messages"] == 2
    assert c["meter"] == "seat"
    # ledger: one priced row for the model, none 'unknown', task total once
    assert [r["model"] for r in store.spend] == [MODEL]
    assert store.spend[0]["usd"] == pytest.approx(want, abs=1e-6)
    assert _task_usd(store) == pytest.approx(want, abs=1e-6)


def test_a_job_whose_cli_also_printed_a_result_is_not_counted_twice(tmp_path, monkeypatch):
    rc, jd, store, _ = _run(tmp_path, monkeypatch, ["claude", "-p", "--output-format", "json", "hi"],
                            extra_env={"FAKE_RESULT": "1"})
    want = _expected_session_usd()
    assert rc == 0
    assert _task_usd(store) == pytest.approx(want, abs=1e-6), "result event + transcript booked twice"
    assert len(store.spend) == 1


def test_two_sessions_in_one_wrapper_job_each_count_once(tmp_path, monkeypatch):
    script = "claude -p one\nFAKE_TAG=b claude -p two\n"
    rc, jd, store, argv = _run(tmp_path, monkeypatch, ["bash", "-c", script])
    assert rc == 0 and len(argv) == 2 and argv[0][1] != argv[1][1]
    want = 2 * _expected_session_usd()
    assert json.loads((jd / "cost.json").read_text())["usd"] == pytest.approx(want, abs=1e-6)
    assert _task_usd(store) == pytest.approx(want, abs=1e-6)


def test_a_resumed_session_prices_only_what_this_job_added(tmp_path, monkeypatch):
    home = tmp_path / "home"
    d = home / ".claude" / "projects" / "-old"
    d.mkdir(parents=True)
    old = datetime.fromtimestamp(time.time() - 3600, timezone.utc).isoformat()
    (d / f"{SID}.jsonl").write_text(json.dumps({
        "type": "assistant", "timestamp": old,
        "message": {"id": "old1", "model": MODEL, "usage": {"input_tokens": 10**7}}}) + "\n")
    rc, jd, store, argv = _run(tmp_path, monkeypatch, ["claude", "-p", "--resume", SID, "go on"],
                               extra_env={"FAKE_TAG": "new"})
    assert _guarded(argv[0]) == ["-p", "--resume", SID, "go on"]          # no second flag
    c = json.loads((jd / "cost.json").read_text())
    assert c["usd"] == pytest.approx(_expected_session_usd(), abs=1e-6)


def test_an_unknown_model_stays_unpriced(tmp_path, monkeypatch):
    rc, jd, store, _ = _run(tmp_path, monkeypatch, ["claude", "-p", "hi"],
                            extra_env={"FAKE_MODEL": "claude-mystery-9"})
    c = json.loads((jd / "cost.json").read_text())
    assert c["unpriced_models"] == ["claude-mystery-9"] and c["complete"] is False
    assert c["usd"] == 0
    assert [r["usd"] for r in store.spend] == [None]
    assert _task_usd(store) == 0


def test_an_untracked_launch_leaves_an_unpriced_gap(tmp_path, monkeypatch):
    script = "claude -p one\nclaude -p -c two\n"
    rc, jd, store, _ = _run(tmp_path, monkeypatch, ["bash", "-c", script])
    c = json.loads((jd / "cost.json").read_text())
    assert c["untracked"] == 1 and c["complete"] is False
    assert sorted(r["model"] for r in store.spend) == [MODEL, "unknown"]
    assert [r["usd"] for r in store.spend if r["model"] == "unknown"] == [None]


def test_a_non_claude_job_has_no_cost_file_and_books_as_before(tmp_path, monkeypatch):
    rc, jd, store, argv = _run(tmp_path, monkeypatch, ["bash", "-c", "echo hello; exit 3"])
    assert rc == 3 and argv == []
    assert not (jd / "cost.json").exists() and not (jd / job_cost.SESSIONS_FILE).exists()
    assert [r["model"] for r in store.spend] == ["unknown"]


def test_cost_file_and_log_carry_no_transcript_text_or_credential(tmp_path, monkeypatch):
    rc, jd, store, _ = _run(tmp_path, monkeypatch, ["claude", "-p", "hi"])
    for p in (jd / "cost.json", jd / job_cost.SESSIONS_FILE, jd / "log"):
        t = p.read_text()
        assert SECRET_TEXT not in t and SEAT not in t and FAKE not in t


def test_the_job_dir_comes_from_the_shim_file_not_the_jobs_env(tmp_path, monkeypatch):
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    script = f"export NEO_JOB_DIR={elsewhere}\nexport NEO_DETACH_SHIM_JOB={elsewhere}\nclaude -p hi\n"
    rc, jd, store, _ = _run(tmp_path, monkeypatch, ["bash", "-c", script])
    assert (jd / "cost.json").exists()
    assert not (elsewhere / job_cost.SESSIONS_FILE).exists()


# ------------------------------------------------------------- fail open

def test_pricing_crash_changes_nothing_but_the_cost(tmp_path, monkeypatch, capsys):
    def boom(jd):
        raise RuntimeError("pricing exploded")
    monkeypatch.setattr(job_cost, "price_job", boom)
    rc, jd, store, _ = _run(tmp_path, monkeypatch, ["claude", "-p", "hi"], extra_env={"FAKE_RC": "0"})
    assert rc == 0
    assert not (jd / "cost.json").exists()
    assert [r["model"] for r in store.spend] == ["unknown"]       # settled once, as before
    assert "cost: not recorded (RuntimeError)" in capsys.readouterr().out   # stdout IS the job log


def test_pricing_crash_keeps_a_failing_exit_code(tmp_path, monkeypatch):
    monkeypatch.setattr(job_cost, "price_job", lambda jd: (_ for _ in ()).throw(OSError("x")))
    rc, jd, store, _ = _run(tmp_path, monkeypatch, ["claude", "-p", "hi"], extra_env={"FAKE_RC": "5"})
    assert rc == 5


def test_ledger_mapping_crash_settles_the_original_result(tmp_path, monkeypatch):
    monkeypatch.setattr(job_cost, "ledger_result", lambda *a: 1 / 0)
    rc, jd, store, _ = _run(tmp_path, monkeypatch, ["claude", "-p", "hi"])
    assert rc == 0 and [r["model"] for r in store.spend] == ["unknown"]
    assert not (jd / "cost.json").exists()


def test_cost_file_write_crash_keeps_rc_and_ledger(tmp_path, monkeypatch, capsys):
    def boom(*a, **k):
        raise PermissionError("ro")
    monkeypatch.setattr(job_cost, "write_cost", boom)
    rc, jd, store, _ = _run(tmp_path, monkeypatch, ["claude", "-p", "hi"], extra_env={"FAKE_RC": "2"})
    assert rc == 2
    assert [r["model"] for r in store.spend] == [MODEL]
    assert "cost: cost.json not written (PermissionError)" in capsys.readouterr().out


def test_missing_transcript_is_untracked_not_zero(tmp_path, monkeypatch):
    rc, jd, store, _ = _run(tmp_path, monkeypatch, ["claude", "-p", "hi"],
                            extra_env={"FAKE_NO_TRANSCRIPT": "1"})
    assert rc == 0
    c = job_cost.price_job(jd)
    assert c["usd"] is None and c["untracked"] == 1
    assert job_cost.read_cost(jd) is None      # nothing for the tile to show


def test_shim_record_failure_launches_the_original_args(tmp_path, monkeypatch):
    """The shim's recorder cannot write (job dir gone): claude still runs,
    untagged, with exactly the args it was given."""
    realbin = _realbin(tmp_path)
    (tmp_path / "home").mkdir()
    snap = json.dumps({k: None for k in so.CREDENTIAL_ENV_NAMES})
    env = {"PATH": f"{realbin}:/usr/bin:/bin", "PROBE_DIR": str(tmp_path), "HOME": str(tmp_path / "home"),
           detach.PIN_ENV: snap, detach.SHIM_JOB_ENV: str(tmp_path / "no" / "such" / "dir")}
    import subprocess
    r = subprocess.run([sys.executable, "-I", str(base._P), "_shim", "-p", "hi"],
                       env=env, capture_output=True, text=True, timeout=30)
    assert r.returncode == 0, r.stderr
    assert _guarded(json.loads((tmp_path / "argv").read_text())) == ["-p", "hi"]
    assert "session not tagged" in r.stderr


def test_an_old_shim_without_the_job_dir_is_untouched(tmp_path):
    realbin = _realbin(tmp_path)
    (tmp_path / "home").mkdir()
    snap = json.dumps({k: None for k in so.CREDENTIAL_ENV_NAMES})
    env = {"PATH": f"{realbin}:/usr/bin:/bin", "PROBE_DIR": str(tmp_path), "HOME": str(tmp_path / "home"),
           detach.PIN_ENV: snap}
    import subprocess
    r = subprocess.run([sys.executable, "-I", str(base._P), "_shim", "-p", "hi"],
                       env=env, capture_output=True, text=True, timeout=30)
    assert r.returncode == 0
    assert _guarded(json.loads((tmp_path / "argv").read_text())) == ["-p", "hi"]


def test_cmd_run_writes_exit_and_done_when_pricing_crashes(tmp_path, monkeypatch):
    jd = tmp_path / "jr"
    jd.mkdir()
    detach._write_json(jd / "job.json", {"name": "jr", "cmd": ["true"]})
    monkeypatch.setattr(detach, "_cancel", lambda *a, **k: None)
    monkeypatch.setattr(detach, "_revoke_job_cred", lambda *a, **k: None)
    monkeypatch.setattr(detach, "_revoke_prior_creds", lambda *a, **k: 0)
    woke = []
    monkeypatch.setattr(detach, "_wake", lambda job, text, **k: woke.append(text) or "rid")

    def run(jd_, job):
        detach._job_cost(jd_)   # the real fail-open wrapper around a crash
        return 4
    monkeypatch.setattr(job_cost, "price_job", lambda jd_: 1 / 0)
    monkeypatch.setattr(detach, "_run_with_auth", run)
    assert detach.cmd_run(jd) == 0
    assert (jd / "exit").read_text().strip() == "4" and (jd / "DONE").exists() and woke


# ------------------------------------------------------------- the tile

def _tile_fields(tmp_path, cost, cmd=("claude", "-p", "x")):
    jd = tmp_path / "tj"
    jd.mkdir(exist_ok=True)
    if cost is not None:
        (jd / "cost.json").write_text(cost if isinstance(cost, str) else json.dumps(cost))
    return task_workers._job_cost_fields(jd, {"cmd": list(cmd)})


def test_tile_reads_cost_json(tmp_path):
    f = _tile_fields(tmp_path, {"usd": 1.23456, "complete": True, "meter": "api", "untracked": 0})
    assert f["cost_usd"] == 1.2346 and f["cost_lower_bound"] is False
    assert "this job's claude" in f["cost_note"] and "seat" not in f["cost_note"]


def test_tile_says_seat_figures_are_api_rate_equivalents(tmp_path):
    f = _tile_fields(tmp_path, {"usd": 2.0, "complete": True, "meter": "seat"})
    assert "API-rate equivalent, not money billed" in f["cost_note"]


def test_tile_marks_a_wrapper_or_incomplete_job_as_a_lower_bound(tmp_path):
    assert _tile_fields(tmp_path, {"usd": 1.0, "complete": True}, cmd=("bash", "run.sh"))["cost_lower_bound"] is True
    f = _tile_fields(tmp_path, {"usd": 1.0, "complete": False, "untracked": 2})
    assert f["cost_lower_bound"] is True and "2 launch(es)" in f["cost_note"]


@pytest.mark.parametrize("cost", [None, "{not json", {"usd": None}, {"usd": -1}, "[]"])
def test_tile_is_blank_without_a_sane_cost_file(tmp_path, cost):
    assert _tile_fields(tmp_path, cost) == {"cost_usd": None, "cost_lower_bound": None, "cost_note": None}


def test_price_usage_never_guesses():
    u = {"input_tokens": 1000, "output_tokens": 100}
    assert job_cost.price_usage(MODEL, u) > 0
    assert job_cost.price_usage("claude-mystery-9", u) is None
    assert job_cost.price_usage(MODEL, dict(u, speed="fast")) is None   # fast mode: not on the card


def test_a_given_session_then_its_resume_in_one_job_counts_each_message_once(tmp_path, monkeypatch):
    script = (f"claude -p --session-id {SID} one\n"
              f"FAKE_TAG=b claude -p --resume {SID} two\n")
    rc, jd, store, argv = _run(tmp_path, monkeypatch, ["bash", "-c", script])
    assert [a.count("--session-id") + a.count("--resume") for a in argv] == [1, 1]
    want = 2 * _expected_session_usd()
    assert json.loads((jd / "cost.json").read_text())["usd"] == pytest.approx(want, abs=1e-6)
    assert _task_usd(store) == pytest.approx(want, abs=1e-6)
