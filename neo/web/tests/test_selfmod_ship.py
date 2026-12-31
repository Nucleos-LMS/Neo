"""tools/selfmod_ship.py: the one deterministic ship command.

Subprocess is MOCKED throughout -- nothing here runs git, pushes, or touches
prod. Paths are relative to __file__ (the gate runs this in a worktree).
"""
import importlib.util
import io
import json
import subprocess
from pathlib import Path

import pytest

_TOOL = Path(__file__).resolve().parents[3] / "tools" / "selfmod_ship.py"
_spec = importlib.util.spec_from_file_location("selfmod_ship_under_test", _TOOL)
ship = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(ship)

BASE = ["--name", "fix-thing", "--authorized-by", "avery@org7.example", "--task", "42"]


# --- arg parsing ------------------------------------------------------------
def test_parses_repeatables():
    a = ship.parse_args(BASE + ["--merge", "origin/a", "--merge", "origin/b",
                                "--test", "x/test_a.py", "--test", "y/"])
    assert a.merge == ["origin/a", "origin/b"]
    assert a.test == ["x/test_a.py", "y/"]
    assert a.task == 42 and a.authorized_by == "avery@org7.example"


@pytest.mark.parametrize("bad", [
    ["--name", "Fix Thing", "--authorized-by", "avery@org7.example", "--task", "1"],
    ["--name", "fix-2026-12-10", "--authorized-by", "avery@org7.example", "--task", "1"],
    ["--name", "fix", "--authorized-by", "owner", "--task", "1"],
    ["--name", "fix", "--authorized-by", "avery@org7.example", "--task", "0"],
    ["--name", "fix", "--authorized-by", "avery@org7.example"],
    BASE + ["--patch-script", "/nonexistent/patch.py"],
])
def test_rejects_bad_args(bad):
    with pytest.raises(SystemExit):
        ship.parse_args(bad)


def test_branch_carries_pacific_date():
    import datetime as dt
    # 03:00 UTC is still Dec 10 in Pacific time.
    assert ship.pacific_date(dt.datetime(2026, 12, 11, 3, tzinfo=dt.timezone.utc)) == "2026-12-10"
    s = ship.Shipper(ship.parse_args(BASE), repo=Path("/x"), today="2026-12-10")
    assert s.branch == "selfmod/fix-thing-2026-12-10"


# --- trailers ---------------------------------------------------------------
def test_merge_message_always_has_authorized_by():
    msg = ship.merge_message("origin/selfmod/x", "selfmod/y-2026-12-10", "a@b.com")
    assert "\nAuthorized-By: a@b.com" in msg
    assert ship.CO_AUTHOR in msg


class FakeRun:
    """Records every command; answers from a script of (matcher -> result)."""

    def __init__(self, wt: Path, pytest_out="5 passed in 0.1s", pytest_rc=0):
        self.calls = []
        self.wt = wt
        self.pytest_out = pytest_out
        self.pytest_rc = pytest_rc

    def __call__(self, cmd, cwd=None, env=None, capture_output=True, text=True, input=None,
                 preexec_fn=None):
        self.calls.append({"cmd": list(cmd), "cwd": cwd, "env": env, "input": input,
                           "preexec_fn": preexec_fn})
        out, rc = "", 0
        if cmd[:2] == ["git", "show-ref"]:
            rc = 1  # branch does not exist locally
        elif cmd[:2] == ["git", "ls-remote"]:
            out = ""
        elif cmd[0] == "bash" and cmd[1].endswith("selfmod_worktree.sh"):
            out = f"{self.wt}\n"
        elif "pytest" in cmd:
            out, rc = self.pytest_out, self.pytest_rc
        elif cmd[:3] == ["git", "diff", "--cached"]:
            rc = 1  # something staged
        elif cmd[:2] == ["git", "rev-parse"]:
            out = "abc123\n"
        return subprocess.CompletedProcess(cmd, rc, out, "")


def _shipper(tmp_path, argv, **kw):
    wt = tmp_path / "wt"
    (wt / "neo" / "channels" / "voice").mkdir(parents=True)
    fake = FakeRun(wt, **kw)
    s = ship.Shipper(ship.parse_args(argv), repo=tmp_path / "repo", run=fake,
                     out=io.StringIO(), today="2026-12-10")
    return s, fake


def test_every_merge_commit_carries_trailer(tmp_path):
    s, fake = _shipper(tmp_path, BASE + ["--merge", "origin/a", "--merge", "origin/b"])
    assert s.run() == 0
    merges = [c["cmd"] for c in fake.calls if c["cmd"][:2] == ["git", "merge"]]
    assert len(merges) == 2
    for m in merges:
        msg = m[m.index("-m") + 1]
        assert "Authorized-By: avery@org7.example" in msg


def test_commit_has_both_trailers_and_check_uses_deployed_db(tmp_path):
    s, fake = _shipper(tmp_path, BASE + ["--message", "Fix the thing"])
    assert s.run() == 0
    commit = next(c for c in fake.calls if c["cmd"][:2] == ["git", "commit"])
    assert commit["input"].startswith("Fix the thing")
    assert "Authorized-By: avery@org7.example" in commit["input"]
    assert ship.CO_AUTHOR in commit["input"]
    check = next(c for c in fake.calls if any("neo_promote.py" in x for x in c["cmd"]))
    # The scratch repo keeps its OWN database: never the box's deployed one.
    db = Path(check["env"]["NEO_STATE_DB"])
    assert db == ship.check_state_db(tmp_path / "repo")
    assert db.name == "state.db" and db.is_relative_to(tmp_path / "repo")
    assert ["--check", "--task", "42"] == check["cmd"][-3:]
    out = s.out.getvalue().strip().splitlines()
    final = json.loads(out[-1])
    assert final["branch"] == "selfmod/fix-thing-2026-12-10"
    assert final["sha"] == "abc123" and final["check_exit"] == 0
    for step in ("worktree", "hooks", "merge", "patch", "tests", "commit", "push", "check"):
        assert f"== {step}" in out


def test_pytest_env_and_flags(tmp_path):
    s, fake = _shipper(tmp_path, BASE + ["--test", "neo/web/tests/test_x.py"])
    assert s.run() == 0
    runs = [c for c in fake.calls if "pytest" in c["cmd"]]
    assert len(runs) == 2  # the targets + the voice gate
    for c in runs:
        assert c["env"]["PYTHONPATH"] == str(s.wt)
        assert "no:cacheprovider" in c["cmd"]
        assert f"--rootdir={s.wt}" in c["cmd"]
    assert runs[1]["cwd"] == str(s.wt / "neo" / "channels" / "voice")


# --- a gate that ran nothing FAILS -----------------------------------------
@pytest.mark.parametrize("out,rc", [
    ("no tests ran in 0.01s", 5),
    ("no tests ran in 0.01s", 0),         # a wrapper that swallowed rc 5
    ("3 deselected in 0.01s", 0),
    ("", 0),
])
def test_zero_tests_collected_fails(tmp_path, out, rc):
    s, fake = _shipper(tmp_path, BASE, pytest_out=out, pytest_rc=rc)
    assert s.run() == 1
    text = s.out.getvalue()
    assert "FAILED at step 'tests'" in text and "NO tests" in text
    # stopped: never committed, never pushed, never checked
    assert not any(c["cmd"][:2] in (["git", "commit"], ["git", "push"]) for c in fake.calls)
    assert not any("neo_promote.py" in " ".join(c["cmd"]) for c in fake.calls)


def test_failing_tests_stop_before_push(tmp_path):
    s, fake = _shipper(tmp_path, BASE, pytest_out="1 failed, 4 passed in 1s", pytest_rc=1)
    assert s.run() == 1
    assert "FAILED at step 'tests'" in s.out.getvalue()
    assert not any(c["cmd"][:2] == ["git", "push"] for c in fake.calls)


def test_refuses_existing_branch_on_origin(tmp_path):
    s, fake = _shipper(tmp_path, BASE)
    orig = fake.__call__

    def run(cmd, **kw):
        if cmd[:2] == ["git", "ls-remote"]:
            return subprocess.CompletedProcess(cmd, 0, "abc\trefs/heads/x\n", "")
        return orig(cmd, **kw)
    s._run = run
    assert s.run() == 1
    assert "already exists on origin" in s.out.getvalue()


def test_pytest_counts_parses_summary():
    c = ship.pytest_counts("....\n1 failed, 37 passed, 2 skipped, 1 error in 3.2s")
    assert c == {"failed": 1, "passed": 37, "skipped": 2, "errors": 1}
    assert ship.ran_tests({"deselected": 4}) == 0


def test_pytest_counts_finds_summary_before_teardown_traceback():
    # Playwright teardown noise (stderr, appended AFTER stdout)
    # pushed the summary out of a 5-line tail -> "ran NO tests" on 24/24.
    out = ("........................\n"
           "======================== 24 passed, 1 warning in 41.07s ========================\n"
           "\n" + "\n".join([
               "Exception ignored in: <function BaseSubprocessTransport.__del__>",
               "Traceback (most recent call last):",
               '  File "/usr/lib/python3.12/asyncio/base_subprocess.py", line 126, in __del__',
               "    self.close()",
               '  File "/usr/lib/python3.12/asyncio/base_subprocess.py", line 104, in close',
               "    proto.pipe.close()",
               "RuntimeError: Event loop is closed",
           ]))
    c = ship.pytest_counts(out)
    assert c == {"passed": 24}
    assert ship.ran_tests(c) == 24


def test_pytest_counts_uses_last_summary_line():
    out = "3 failed, 1 passed in 1s\nretrying...\n=== 4 passed in 2.0s ===\nnoise\n" + "x\n" * 50
    assert ship.pytest_counts(out) == {"passed": 4}


def test_worktree_script_rejects_bad_date_before_git(tmp_path):
    sh = _TOOL.parent / "selfmod_worktree.sh"
    p = subprocess.run(["bash", str(sh), "x"], capture_output=True, text=True,
                       env={"PATH": "/usr/bin:/bin", "NEO_SELFMOD_DATE": "12/10/2026",
                            "NEO_REPO_DIR": str(tmp_path)})
    assert p.returncode == 2 and "YYYY-MM-DD" in p.stderr


def test_worktree_script_rejects_dated_name_before_git(tmp_path):
    """A dated <what-changed> doubled the date in the branch name."""
    sh = _TOOL.parent / "selfmod_worktree.sh"
    p = subprocess.run(["bash", str(sh), "tagfix-2026-12-10"], capture_output=True, text=True,
                       env={"PATH": "/usr/bin:/bin", "NEO_SELFMOD_DATE": "2026-12-10",
                            "NEO_REPO_DIR": str(tmp_path)})
    assert p.returncode == 2 and "must not carry a date" in p.stderr


# --- commit identity: "Neo (for <requester>)" --------
SAM = "sam.rivera@example.com"
BASE_SAM = ["--name", "fix-thing", "--authorized-by", SAM, "--task", "42"]


def _users_db(path, rows):
    import sqlite3
    c = sqlite3.connect(path)
    c.execute("CREATE TABLE users (id TEXT PRIMARY KEY, email TEXT NOT NULL UNIQUE, name TEXT)")
    for i, (email, name) in enumerate(rows):
        c.execute("INSERT INTO users VALUES (?, ?, ?)", (str(i), email, name))
    c.commit()
    c.close()


def _ident_env(call):
    env = call["env"] or {}
    return ((env.get("GIT_AUTHOR_NAME"), env.get("GIT_AUTHOR_EMAIL")),
            (env.get("GIT_COMMITTER_NAME"), env.get("GIT_COMMITTER_EMAIL")))


def test_commit_and_merges_are_authored_and_committed_as_neo_for_requester(tmp_path, monkeypatch):
    db = tmp_path / "state.db"
    _users_db(db, [(SAM, "Jordan Example-Sample")])
    monkeypatch.setenv("NEO_STATE_DB", str(db))
    s, fake = _shipper(tmp_path, BASE_SAM + ["--merge", "origin/a", "--message", "Fix it"])
    assert s.run() == 0
    want = ("Neo (for Jordan Example-Sample)", SAM)
    commit = next(c for c in fake.calls if c["cmd"][:2] == ["git", "commit"])
    merges = [c for c in fake.calls if c["cmd"][:2] == ["git", "merge"]]
    assert merges, "the --merge ref was merged"
    for call in [commit, *merges]:
        assert _ident_env(call) == (want, want), call["cmd"]


def test_users_db_is_opened_read_only(tmp_path, monkeypatch):
    db = tmp_path / "state.db"
    _users_db(db, [(SAM, "Jordan Example-Sample")])
    db.chmod(0o444)
    monkeypatch.setenv("NEO_STATE_DB", str(db))
    before = db.stat().st_mtime_ns
    assert ship.requester_full_name("SAM.Rivera@example.com", repo=tmp_path) == "Jordan Example-Sample"
    assert db.stat().st_mtime_ns == before
    assert not (tmp_path / "state.db-journal").exists()


def test_identity_falls_back_to_flag_then_local_part(tmp_path, monkeypatch):
    monkeypatch.setenv("NEO_STATE_DB", str(tmp_path / "missing.db"))
    assert ship.requester_full_name("jane.q-doe@x.com", repo=tmp_path) == "Jane Q Doe"
    assert ship.requester_full_name("jane@x.com", repo=tmp_path,
                                    override="Jane <Evil>\nName") == "Jane Evil Name"
    # A DB without a users table (or without this row) falls through too.
    db = tmp_path / "state.db"
    _users_db(db, [("other@x.com", "Someone Else")])
    monkeypatch.setenv("NEO_STATE_DB", str(db))
    assert ship.requester_full_name("sam@x.com", repo=tmp_path) == "Sam"
    a = ship.parse_args(BASE_SAM + ["--author-name", "S. R."])
    s = ship.Shipper(a, repo=tmp_path, out=io.StringIO(), today="2026-12-10")
    assert s.ident == ("Neo (for S. R.)", SAM)


def test_agent_trailers_on_commit_and_merges(tmp_path, monkeypatch):
    monkeypatch.setenv("NEO_STATE_DB", str(tmp_path / "missing.db"))
    s, fake = _shipper(tmp_path, BASE_SAM + ["--merge", "origin/a"])
    assert s.run() == 0
    commit = next(c for c in fake.calls if c["cmd"][:2] == ["git", "commit"])
    merge = next(c["cmd"] for c in fake.calls if c["cmd"][:2] == ["git", "merge"])
    for msg in (commit["input"], merge[merge.index("-m") + 1]):
        assert f"\nAuthorized-By: {SAM}" in msg
        assert "\nAgent: Neo\n" in msg
        assert f"\nAgent-Operator: {SAM}\n" in msg


def test_trailers_are_not_duplicated_when_already_present():
    msg = ship.with_trailers(f"Fix\n\nAgent: Neo\nAgent-Operator: {SAM}",
                             SAM)
    assert msg.count("Agent: Neo") == 1
    assert msg.count("Agent-Operator:") == 1
    assert msg.count(f"Authorized-By: {SAM}") == 1


def test_real_git_commit_carries_identity_and_passes_the_hook(tmp_path):
    """End to end against real git + the real commit-msg hook: the identity
    lands on %an/%ae AND %cn/%ce, and the hook still demands Authorized-By."""
    hook_src = Path(__file__).resolve().parents[3] / "tools" / "githooks" / "commit-msg"
    repo = tmp_path / "r"
    repo.mkdir()
    def g(*a, **kw):
        return subprocess.run(["git", *a], cwd=repo, capture_output=True, text=True, **kw)
    g("init", "-q", "-b", "selfmod/x-2026-12-17")
    g("config", "user.name", "Wrong Person"); g("config", "user.email", "wrong@x.com")
    hooks = repo / ".git" / "hooks"
    hooks.mkdir(exist_ok=True)
    (hooks / "commit-msg").write_text(hook_src.read_text())
    (hooks / "commit-msg").chmod(0o755)
    (repo / "f").write_text("x\n")
    g("add", "-A")
    env = ship.identity_env(*ship.commit_identity(SAM, "Jordan Example-Sample"))
    bad = g("commit", "-q", "-F", "-", input="no trailer\n", env=env)
    assert bad.returncode != 0, "the hook must still refuse a commit with no Authorized-By"
    ok = g("commit", "-q", "-F", "-", input=ship.with_trailers("Fix", SAM), env=env)
    assert ok.returncode == 0, ok.stderr
    who = g("log", "-1", "--format=%an <%ae>|%cn <%ce>").stdout.strip()
    assert who == (f"Neo (for Jordan Example-Sample) <{SAM}>|"
                   f"Neo (for Jordan Example-Sample) <{SAM}>")


# --- a turn's own environment never reaches the gate (audit systemic #6) ----
def test_turn_env_is_stripped_from_tests_and_check(tmp_path, monkeypatch):
    """selfmod_ship runs INSIDE a turn. Its pytest and its --check used to
    inherit the turn token (every Store() in a suite then refuses as "inside
    a turn"), the autorecord dirs and a PYTHONPATH naming the deployed tree."""
    for k, v in {"NEO_TURN_TOKEN": "tok", "ECHO_TURN_TOKEN": "tok",
                 "NEO_AUTORECORD_ROOT": "/x", "ECHO_AUTORECORD_DIR": "/x",
                 "SOME_AUTORECORD_FLAG": "1", "PYTHONPATH": "/deployed",
                 "KEEP_ME": "yes"}.items():
        monkeypatch.setenv(k, v)
    argv = ["--name", "fix-thing", "--authorized-by", "owner@example.com",
            "--task", "7", "--test", "neo/web/tests/test_x.py"]
    s, fake = _shipper(tmp_path, argv)
    assert s.run() == 0
    runs = [c for c in fake.calls if "pytest" in c["cmd"]]
    check = next(c for c in fake.calls if any("neo_promote.py" in x for x in c["cmd"]))
    for c in runs + [check]:
        env = c["env"]
        for k in ("NEO_TURN_TOKEN", "ECHO_TURN_TOKEN", "NEO_AUTORECORD_ROOT",
                  "ECHO_AUTORECORD_DIR", "SOME_AUTORECORD_FLAG"):
            assert k not in env, (k, c["cmd"])
        assert env["KEEP_ME"] == "yes"
    for c in runs:
        assert c["env"]["PYTHONPATH"] == str(s.wt)
    assert "PYTHONPATH" not in check["env"]
