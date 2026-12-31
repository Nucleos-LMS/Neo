"""Tenant boundary phase 3: the turn env is an ALLOWLIST and every turn
runs as its requester's own OS account.

What was true before this change: a turn's env was the worker's whole
EnvironmentFile — the session secret that signs the turn token, the Slack
bot token, every OAuth client secret — and every turn ran as ``echo`` with
``state.db`` and every workspace readable. These tests pin the two things
that close that:

* ``spawn_options.scrub_turn_env`` blanks (never pops — the SDK merges the
  parent env back) every name a member's turn may not hold, and the engine
  applies it to every isolated turn;
* ``turn_user`` pins one pool account per requester, grants that account the
  task's workspace ONLY, routes the CLI through the sudo wrapper, and FAILS
  CLOSED when isolation is required but unavailable.

Paths are relative to this file: the promotion gate runs the suite in a
detached worktree and must measure the candidate, not the deployed tree.
"""
from __future__ import annotations

import json
import os
import shutil
import stat
import subprocess
import sys
import tempfile
import types
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[3]
for p in (str(ROOT),):
    if p not in sys.path:
        sys.path.insert(0, p)

from neo.core import spawn_options as so  # noqa: E402
from neo.core import turn_user as tu  # noqa: E402

ALEX = "alex@example.com"
HARP = "person13@example.com"


@pytest.fixture(autouse=True)
def _env(monkeypatch):
    monkeypatch.setenv("VULCAN_SESSION_SECRET", "test-secret-not-prod")
    monkeypatch.delenv("ECHO_TURN_USERS", raising=False)
    monkeypatch.delenv("ECHO_TURN_USERS_SUPER_ADMIN", raising=False)
    monkeypatch.delenv("ECHO_TURN_STORE_URL", raising=False)
    # Pool state is per-process; every test starts from "not provisioned".
    monkeypatch.setattr(tu, "pool", lambda: [])
    monkeypatch.setattr(tu, "_HARDENED", False)


# --- the allowlist ------------------------------------------------------------

WORKER_ENV = {
    "PATH": "/usr/bin", "HOME": "/home/svc", "LANG": "C.UTF-8",
    "ANTHROPIC_API_KEY": "sk-org", "CLAUDE_CODE_OAUTH_TOKEN": "",
    "VULCAN_SESSION_SECRET": "signs-every-token", "SLACK_BOT_TOKEN": "xoxb",
    "SLACK_APP_TOKEN": "xapp", "ECHO_APPROVAL_SECRET": "a", "ECHO_DESKTOP_SECRET": "d",
    "TWILIO_AUTH_TOKEN": "t", "MICROSOFT_CLIENT_SECRET": "m", "GOOGLE_CLIENT_SECRET": "g",
    "VAPID_PRIVATE_KEY": "v", "BREX_API_TOKEN": "b", "ELEVENLABS_API_KEY": "e",
    "ALLOWED_USER_IDS": "U1", "VULCAN_ALLOWED_EMAILS": "x", "NEO_MODEL": "claude-x",
    "ECHO_TASK_NUMBER": "7", "ECHO_REQUESTER": HARP, "NEO_TURN_TOKEN": "v1.p.s",
    "ECHO_EXTERNAL_TOOLS": "1", "CLAUDE_CODE_AUTO_COMPACT_WINDOW": "200000",
    "VULCAN_ENV": "prod", "VULCAN_MULTI_USER": "1", "INVOCATION_ID": "systemd",
}


def test_scrub_blanks_every_secret_and_keeps_what_a_turn_needs():
    out, blanked = so.scrub_turn_env(WORKER_ENV)
    for secret in ("VULCAN_SESSION_SECRET", "SLACK_BOT_TOKEN", "SLACK_APP_TOKEN",
                   "ECHO_APPROVAL_SECRET", "ECHO_DESKTOP_SECRET", "TWILIO_AUTH_TOKEN",
                   "MICROSOFT_CLIENT_SECRET", "GOOGLE_CLIENT_SECRET", "VAPID_PRIVATE_KEY",
                   "BREX_API_TOKEN", "ELEVENLABS_API_KEY"):
        assert secret in blanked
        # BLANKED, NOT POPPED: the SDK builds the child env as
        # {**os.environ, **options.env}; a missing key comes back from the
        # parent, an empty one is the only strip that holds.
        assert secret in out and out[secret] == ""
    for keep in ("PATH", "HOME", "ANTHROPIC_API_KEY", "ECHO_TASK_NUMBER", "ECHO_REQUESTER",
                 "NEO_TURN_TOKEN", "ECHO_EXTERNAL_TOOLS", "CLAUDE_CODE_AUTO_COMPACT_WINDOW",
                 "NEO_MODEL", "VULCAN_ENV", "VULCAN_MULTI_USER"):
        assert out[keep] == WORKER_ENV[keep], keep
    # Deployment config that is not a secret is still not a turn's business.
    assert out["ALLOWED_USER_IDS"] == "" and out["INVOCATION_ID"] == ""
    assert "NEO_TURN_TOKEN" not in blanked and "ANTHROPIC_API_KEY" not in blanked


def test_a_secret_under_a_kept_prefix_is_still_blanked():
    out, blanked = so.scrub_turn_env({"ECHO_NEW_WEBHOOK_SECRET": "s", "CLAUDE_FOO_API_KEY": "k",
                                      "ECHO_TURN_RUN_AS": "neo-turn-01"})
    assert blanked == ["CLAUDE_FOO_API_KEY", "ECHO_NEW_WEBHOOK_SECRET"]
    assert out["ECHO_TURN_RUN_AS"] == "neo-turn-01"


class _Store:
    """Just enough store for the engine: roles, audit, pool pins."""

    def __init__(self, roles):
        self.roles = roles
        self.audit = []
        self.pins = {}

    def get_user(self, email):
        r = self.roles.get((email or "").lower())
        return {"email": email, "role": r} if r else None

    def log_turn_audit(self, event, **kw):
        self.audit.append((event, kw))

    # The router asks about the requester's seat: "none
    # connected" authorises the org key; a store that cannot answer refuses.
    def get_user_settings(self, email):
        return {}

    def get_seat_token(self, email):
        return None

    def seat_status(self, email):
        return {}

    def turn_user_for(self, who):
        return self.pins.get(who)

    def assign_turn_user(self, who, name):
        if name in self.pins.values() or who in self.pins:
            return False
        self.pins[who] = name
        return True

    def list_turn_users(self):
        return [{"requester": k, "username": v} for k, v in self.pins.items()]


def _recorder(calls):
    """Records each setfacl call with the real path behind every open handle."""
    return lambda args, fds=(): calls.append(
        [os.readlink(a) if a.startswith("/proc/self/fd/") else a for a in args])


def _roles():
    return _Store({ALEX: "super_admin", HARP: "member"})


def test_engine_scrubs_a_members_turn_and_not_a_super_admins(monkeypatch):
    from neo.core import engine
    monkeypatch.setenv("SLACK_BOT_TOKEN", "xoxb-live")
    monkeypatch.setenv("VULCAN_SESSION_SECRET", "signs-every-token")
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-ant-api03-test-turn-user")
    st = _roles()
    member = engine._turn_env(requester=HARP, store=st, task_number=7)
    assert member["SLACK_BOT_TOKEN"] == "" and member["VULCAN_SESSION_SECRET"] == ""
    assert member["NEO_TURN_TOKEN"].startswith("v1.") and member["ECHO_TASK_NUMBER"] == "7"
    assert member["ECHO_TURN_STORE_URL"].endswith("/internal/turn/store")
    assert [e for e, _ in st.audit] == ["turn_env_scrubbed"]
    detail = st.audit[0][1]["detail"]
    # Secret names lead the row so a 1000-char cap (a CI runner's env has
    # hundreds of names) never hides what was actually blanked.
    assert detail.startswith(f"{len([k for k in member if member[k] == '' and k != 'CLAUDE_CODE_OAUTH_TOKEN'])} blanked; secrets: ")
    assert "VULCAN_SESSION_SECRET" in detail.split("; other:")[0]

    admin = engine._turn_env(requester=ALEX, store=st, task_number=8)
    # A super admin's turn is NOT allowlist-scrubbed (it keeps the org's
    # env and logs no scrub row) — but the SIGNING secrets and the Slack keys
    # are withheld from every turn, super admin included: a turn holding
    # VULCAN_SESSION_SECRET could mint any person's cookie, and one holding a
    # Slack key could post as Neo without asking.
    assert admin["ANTHROPIC_API_KEY"] == "sk-ant-api03-test-turn-user"
    assert admin["SLACK_BOT_TOKEN"] == ""
    assert admin["VULCAN_SESSION_SECRET"] == ""
    assert admin["NEO_TURN_TOKEN"].startswith("v1.") and admin["ECHO_TASK_NUMBER"] == "8"
    assert [e for e, _ in st.audit] == ["turn_env_scrubbed"]
    # No identity is NOT a super admin. A NAMED system job is the
    # internal sentinel that keeps the rest of the env — channels never pass
    # one, and the router refuses any name outside SYSTEM_JOBS.
    nobody = engine._turn_env(requester=None, store=st, task_number=None,
                              system_job="triage")
    assert nobody["ANTHROPIC_API_KEY"] == "sk-ant-api03-test-turn-user"
    assert nobody["SLACK_BOT_TOKEN"] == ""      # triage reads outsiders' mail
    # An UNKNOWN email is not a super admin — and not a user at all: the
    # router refuses to build ANY env for it (fail closed, round 3 B).
    with pytest.raises(Exception, match="unknown_requester"):
        engine._turn_env(requester="who@else.example", store=st, task_number=9)
    with pytest.raises(Exception, match="unknown_principal"):
        engine._turn_env(requester=None, store=st, task_number=None)


# --- the pool account ---------------------------------------------------------

def test_auto_mode_is_off_under_pytest_even_with_a_pool(monkeypatch):
    """The suite's verdict must not depend on which box runs it."""
    monkeypatch.setattr(tu, "pool", lambda: ["neo-turn-01"])
    assert os.environ.get("PYTEST_CURRENT_TEST")
    assert tu.enabled() is False
    monkeypatch.setenv("ECHO_TURN_USERS", "1")
    assert tu.enabled() is True


def test_inert_until_provisioned_and_forced_modes():
    assert tu.enabled() is False                      # auto + no pool
    os.environ["ECHO_TURN_USERS"] = "0"
    assert tu.enabled() is False
    os.environ["ECHO_TURN_USERS"] = "1"
    assert tu.enabled() is True                       # forced on, pool or not
    del os.environ["ECHO_TURN_USERS"]
    tu.pool = lambda: ["neo-turn-01"]
    assert tu.enabled() is False                      # auto is off under pytest


def test_assign_pins_one_account_per_requester_for_good(monkeypatch):
    monkeypatch.setattr(tu, "pool", lambda: ["neo-turn-01", "neo-turn-02"])
    st = _roles()
    assert tu.assign(st, HARP) == "neo-turn-01"
    assert tu.assign(st, "Harp@Other.example".lower()) == "neo-turn-02"
    assert tu.assign(st, HARP) == "neo-turn-01"      # stable
    assert tu.assign(st, "third@x.com") is None       # exhausted: never shared
    assert tu.assign(st, "") is None


def test_apply_is_a_no_op_when_disabled():
    kw = {"env": {"A": "1"}}
    assert tu.apply(kw, workspace="/tmp/x", requester=HARP, store=_roles()) is None
    assert "cli_path" not in kw


def _production(monkeypatch):
    """What an installed Neo sees: no test runner around it."""
    monkeypatch.setattr(tu, "_under_test", lambda: False)
    for name in ("NEO_TURN_USERS", "NEO_ALLOW_SHARED_ACCOUNT", "ECHO_ALLOW_SHARED_ACCOUNT"):
        monkeypatch.delenv(name, raising=False)


def test_outside_tests_every_turn_is_isolated_and_no_pool_means_no_turn(monkeypatch):
    _production(monkeypatch)
    assert tu.enabled() is True                        # no pool, no setting
    monkeypatch.setenv("NEO_TURN_USERS", "0")          # what older installs wrote
    assert tu.enabled() is True
    st = _roles()
    for who in (ALEX, HARP):
        kw = {"env": {}}
        with pytest.raises(tu.TurnUserUnavailable, match="turn_users_provision.sh"):
            tu.apply(kw, workspace="/tmp/x", requester=who, store=st)
        assert "cli_path" not in kw
    with pytest.raises(tu.TurnUserUnavailable):
        tu.apply({"env": {}}, workspace="/tmp/x", requester=ALEX, store=None)


def test_only_the_written_opt_out_brings_the_shared_account_back(monkeypatch, caplog):
    _production(monkeypatch)
    monkeypatch.setenv("NEO_ALLOW_SHARED_ACCOUNT", "1")
    st, kw = _roles(), {"env": {}}
    assert tu.apply(kw, workspace="/tmp/x", requester=HARP, store=st) is None
    assert st.audit[-1][0] == tu.EV_SHARED and "SERVICE account" in caplog.text


def test_super_admins_and_neos_own_jobs_get_separate_accounts(monkeypatch, tmp_path):
    _production(monkeypatch)
    monkeypatch.setattr(tu, "pool", lambda: ["neo-turn-01", "neo-turn-02"])
    monkeypatch.setattr(tu, "harden", lambda *a, **k: [])
    monkeypatch.setattr(tu, "_setfacl", lambda args, fds=(): None)
    st = _roles()
    assert tu.apply({"env": {}}, workspace=tmp_path / "a", requester=ALEX, store=st) == "neo-turn-01"
    assert tu.apply({"env": {}}, workspace=tmp_path / "b", requester=None, store=st,
                    system_job="triage") == "neo-turn-02"
    assert st.pins == {ALEX: "neo-turn-01", "system:triage": "neo-turn-02"}


def test_an_isolated_super_admins_env_loses_the_keys_too(monkeypatch):
    from neo.core import engine
    monkeypatch.setenv("NEO_TURN_USERS", "1")
    monkeypatch.setenv("SLACK_BOT_TOKEN", "INVENTED")
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-ant-api03-test-turn-user")
    assert engine._turn_env(requester=ALEX, store=_roles(), task_number=8)["SLACK_BOT_TOKEN"] == ""


def test_a_claude_command_line_goes_through_the_wrapper(monkeypatch, tmp_path):
    st, _kw, _run = _isolated(monkeypatch, tmp_path, None)
    cmd, env = tu.apply_cli(
        ["claude", "-p", "--settings", "THEIRS", "--", "--settings", "said by a person"],
        {"PATH": "/usr/bin", "SLACK_BOT_TOKEN": "INVENTED", "NEO_TURN_TOKEN": "v1.x.y"},
        workspace=tmp_path / "ws", requester=ALEX, store=st, max_secs=90)
    assert cmd[0] == str(tu.WRAPPER) and cmd[3:] == ["-p", "--", "--settings", "said by a person"]
    assert json.loads(cmd[2])["disableAllHooks"] is False
    assert env["SLACK_BOT_TOKEN"] == "" and env["NEO_TURN_TOKEN"] == "v1.x.y"
    assert env[tu.ENV_RUN_AS] == "neo-turn-01" and env[tu.ENV_MAX_SECS] == "90"


def test_the_wrapper_ends_a_run_at_its_time_limit(tmp_path):
    env = {"PATH": "/usr/bin:/bin", "NEO_TURN_CLI": "/bin/sleep", "NEO_TURN_HOME": str(tmp_path / "h"),
           "NEO_TURN_MAX_SECS": "1"}
    r = subprocess.run([str(ROOT / "tools" / "turn_exec.sh"), "--inner", "20"], env=env, timeout=15)
    assert r.returncode == 124


def test_apply_fails_closed_when_isolation_is_required_but_impossible(monkeypatch):
    monkeypatch.setenv("ECHO_TURN_USERS", "1")        # required
    st = _roles()
    with pytest.raises(tu.TurnUserUnavailable):
        tu.apply({"env": {}}, workspace="/tmp/x", requester=HARP, store=st)
    assert st.audit and st.audit[-1][0] == tu.EV_REFUSED
    # a pool but a refused ACL is just as fatal
    monkeypatch.setattr(tu, "pool", lambda: ["neo-turn-01"])
    monkeypatch.setattr(tu, "harden", lambda *a, **k: [])
    monkeypatch.setattr(tu, "grant_workspace", lambda ws, u: (_ for _ in ()).throw(tu.TurnUserUnavailable("setfacl: no")))
    with pytest.raises(tu.TurnUserUnavailable):
        tu.apply({"env": {}}, workspace="/tmp/x", requester=HARP, store=st)
    assert st.audit[-1][0] == tu.EV_REFUSED and "setfacl" in st.audit[-1][1]["detail"]


def test_apply_routes_the_cli_through_the_wrapper_as_the_pinned_account(monkeypatch, tmp_path):
    monkeypatch.setenv("ECHO_TURN_USERS", "1")        # auto is off under pytest
    monkeypatch.setattr(tu, "pool", lambda: ["neo-turn-01"])
    monkeypatch.setattr(tu, "harden", lambda *a, **k: [])
    calls = []
    monkeypatch.setattr(tu, "_setfacl", _recorder(calls))
    st = _roles()
    ws = tmp_path / "thread-web-abc"
    kw = {"env": {"NEO_TURN_TOKEN": "v1.x.y", "SLACK_BOT_TOKEN": ""}, "cwd": str(ws)}
    user = tu.apply(kw, workspace=ws, requester=HARP, store=st, task_number=7)
    assert user == "neo-turn-01"
    assert kw["cli_path"] == str(tu.WRAPPER)
    env = kw["env"]
    assert env[tu.ENV_RUN_AS] == "neo-turn-01"
    assert env[tu.ENV_HOME] == str(ws / ".home") and (ws / ".home").is_dir()
    assert env[tu.ENV_CLI].endswith("claude")
    assert env["NEO_TURN_TOKEN"] == "v1.x.y"          # untouched
    assert stat.S_IMODE(ws.stat().st_mode) == 0o750
    # the ACL grants THIS account THIS workspace, and the worker keeps its own
    first = calls[0]
    assert "u:neo-turn-01:rwx" in first and "d:u:neo-turn-01:rwx" in first
    assert first[-1] == str(ws)
    assert st.audit[-1][0] == tu.EV_ASSIGNED and st.audit[-1][1]["detail"] == "neo-turn-01"
    assert st.pins == {HARP: "neo-turn-01"}


def _isolated(monkeypatch, tmp_path, settings):
    home = tmp_path / "service"
    (home / ".claude").mkdir(parents=True)
    if settings is not None:
        (home / ".claude" / "settings.json").write_text(settings)
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.delenv("CLAUDE_CONFIG_DIR", raising=False)
    monkeypatch.setenv("ECHO_TURN_USERS", "1")
    monkeypatch.setattr(tu, "pool", lambda: ["neo-turn-01"])
    monkeypatch.setattr(tu, "harden", lambda *a, **k: [])
    monkeypatch.setattr(tu, "_setfacl", lambda args, fds=(): None)
    st, kw = _roles(), {"env": {}}
    return st, kw, lambda: tu.apply(kw, workspace=tmp_path / "ws", requester=HARP, store=st, task_number=7)


def test_an_isolated_turn_gets_the_service_users_guards(monkeypatch, tmp_path):
    """Its HOME is the workspace, so its CLI never reads the file that
    registers the ask-before-sending hooks."""
    hooks = {"PreToolUse": [{"matcher": ".*send_draft.*", "hooks": [
        {"type": "command", "command": "guard || exit 2"}]}]}
    _st, kw, run = _isolated(monkeypatch, tmp_path, json.dumps(
        {"hooks": hooks, "apiKeyHelper": "echo INVENTED", "env": {"K": "INVENTED"}}))
    assert run() == "neo-turn-01"
    given = json.loads(kw["settings"])
    assert set(given) == {"hooks", "disableAllHooks", "env", "disableClaudeAiConnectors"}
    assert given["disableAllHooks"] is False and given["disableClaudeAiConnectors"] is True
    # its own HOME may hold a settings file that sets these: then no hook would run
    assert given["env"] == {"CLAUDE_CODE_SAFE_MODE": "", "CLAUDE_CODE_SIMPLE": ""}
    own, *neos = given["hooks"]["PreToolUse"]
    assert [own] == hooks["PreToolUse"] and _commands(neos) == GUARDS


GUARDS = ["pretooluse_email_send.sh", "pretooluse_shared_post.sh"]


def _commands(entries):
    return [Path(h["command"].split('"')[1]).name for e in entries for h in e["hooks"]]


def test_with_no_settings_file_a_turn_still_gets_neos_guards(monkeypatch, tmp_path):
    _st, kw, run = _isolated(monkeypatch, tmp_path, None)
    assert run() == "neo-turn-01"
    entries = json.loads(kw["settings"])["hooks"]["PreToolUse"]
    assert _commands(entries) == GUARDS
    for e in entries:
        command = e["hooks"][0]["command"]
        assert Path(command.split('"')[1]).is_file() and command.endswith("|| exit 2")


def test_a_guard_the_file_names_already_is_not_given_twice(monkeypatch, tmp_path):
    from neo.core import spawn_options as so
    ours = so.send_guards()
    assert so.send_guards(ours) == ours


@pytest.mark.parametrize("text", ["{ broken INVENTED", '{"hooks": {"Stop": ["INVENTED"]}}', '{"hooks": {"Stop": 5, "x": "INVENTED"}}'])
def test_guards_that_cannot_be_read_stop_the_turn(monkeypatch, tmp_path, text):
    st, _kw, run = _isolated(monkeypatch, tmp_path, text)
    with pytest.raises(tu.TurnUserUnavailable) as e:
        run()
    assert "guards" in str(e.value) and "INVENTED" not in str(e.value)
    assert st.audit[-1][0] == tu.EV_REFUSED


def test_grant_makes_the_guard_files_read_only_to_the_turn(monkeypatch, tmp_path):
    calls = []
    monkeypatch.setattr(tu, "_setfacl", _recorder(calls))
    ws = tmp_path / "ws"
    (ws / ".claude").mkdir(parents=True)
    (ws / ".claude" / "settings.local.json").write_text("{}")
    (ws / "CLAUDE.md").write_text("# system prompt")
    tu.grant_workspace(ws, "neo-turn-02")
    ro_paths = {p for c in calls if "u:neo-turn-02:rX" in c
                for p in c if not p.startswith("-") and not p.startswith(("u:", "d:"))}
    assert {str(ws / ".claude"), str(ws / "CLAUDE.md"),
            str(ws / ".claude" / "settings.local.json")} <= ro_paths
    assert any("d:u:neo-turn-02:rX" in c and c[-1] == str(ws / ".claude") for c in calls)


def test_owned_tree_excludes_paths_another_uid_owns(monkeypatch, tmp_path):
    ws = tmp_path / "ws"
    (ws / ".home" / ".claude").mkdir(parents=True)
    (ws / ".home" / ".claude" / "remote-settings.json").write_text("{}")
    (ws / "NOTES.md").write_text("x")
    # everything here IS ours — both lists fill
    dirs, files = tu._owned_tree(ws)
    assert str(ws) in dirs and str(ws / ".home" / ".claude") in dirs
    assert str(ws / "NOTES.md") in files
    assert str(ws / ".home" / ".claude" / "remote-settings.json") in files
    # simulate the pool account owning one file: it must drop out, siblings stay
    real_lstat = os.lstat
    foreign = str(ws / ".home" / ".claude" / "remote-settings.json")

    def fake_lstat(p, *a, **k):
        st = real_lstat(p, *a, **k)
        if str(p) == foreign:
            vals = list(st)
            vals[4] = st.st_uid + 1  # st_uid
            return os.stat_result(vals)
        return st

    monkeypatch.setattr(tu.os, "lstat", fake_lstat)
    dirs, files = tu._owned_tree(ws)
    assert foreign not in files
    assert str(ws / "NOTES.md") in files and str(ws) in dirs


def test_warm_regrant_never_setfacls_a_pool_owned_file(monkeypatch, tmp_path):
    """The refusal: the turn's own files (created as its pool
    account) made the blind recursive re-grant EPERM and refused the turn."""
    calls = []
    monkeypatch.setattr(tu, "_setfacl", _recorder(calls))
    ws = tmp_path / "ws"
    (ws / ".home" / ".claude").mkdir(parents=True)
    pool_file = ws / ".home" / ".claude" / "remote-settings.json"
    pool_file.write_text("{}")
    real_lstat = os.lstat

    def fake_lstat(p, *a, **k):
        st = real_lstat(p, *a, **k)
        if str(p) == str(pool_file):
            vals = list(st)
            vals[4] = st.st_uid + 1
            return os.stat_result(vals)
        return st

    monkeypatch.setattr(tu.os, "lstat", fake_lstat)
    (ws / "NOTES.md").write_text("ours")
    tu.grant_workspace(ws, "neo-turn-03")  # must not raise
    granted = {p for c in calls for p in c if p.startswith(str(ws))}
    assert str(pool_file) not in granted
    assert str(ws / ".home") in granted  # owned siblings still granted
    # an owned FILE still gets the turn's rwx grant
    assert any("u:neo-turn-03:rwx" in c and str(ws / "NOTES.md") in c for c in calls)


def test_grant_survives_an_unlistable_pool_dir(monkeypatch, tmp_path):
    if os.getuid() == 0:
        pytest.skip("mode-0 dirs do not block root")
    calls = []
    monkeypatch.setattr(tu, "_setfacl", _recorder(calls))
    ws = tmp_path / "ws"
    sealed = ws / ".home" / ".claude" / "sessions"
    sealed.mkdir(parents=True)
    (sealed / "live.jsonl").write_text("")
    os.chmod(sealed, 0)
    try:
        tu.grant_workspace(ws, "neo-turn-03")  # walk EPERMs inside; no raise
    finally:
        os.chmod(sealed, 0o700)
    granted = {p for c in calls for p in c if p.startswith(str(ws))}
    assert str(ws / ".home") in granted
    assert str(sealed / "live.jsonl") not in granted


def test_setfacl_paths_batches_and_skips_empty(monkeypatch, tmp_path):
    calls = []
    monkeypatch.setattr(tu, "_setfacl", _recorder(calls))
    tu._setfacl_paths(["-m", "u:x:rwx"], [], tmp_path)
    assert calls == []
    paths = [str(tmp_path / str(i)) for i in range(tu._FACL_BATCH + 1)]
    for p in paths:
        Path(p).write_text("")
    tu._setfacl_paths(["-m", "u:x:rwx"], paths, tmp_path)
    assert len(calls) == 2
    assert sorted(a for c in calls for a in c if a.startswith("/")) == sorted(paths)


def test_a_path_swapped_for_a_link_is_never_granted(monkeypatch, tmp_path):
    """A job the turn left behind swaps a listed path for a link to the database
    before the grant: the grant must not land there."""
    calls = []
    monkeypatch.setattr(tu, "_setfacl", _recorder(calls))
    ws, db = tmp_path / "ws", tmp_path / "state.db"
    (ws / "d").mkdir(parents=True)
    db.write_text("INVENTED")
    (ws / "link").symlink_to(db)
    os.link(db, ws / "hard")
    (ws / "up").symlink_to(tmp_path)
    tu._setfacl_paths(["-m", "u:x:rwx"], [str(ws / n) for n in ("link", "hard", "up/state.db", "gone", "d")], ws)
    assert [a for c in calls for a in c if a.startswith("/")] == [str(ws / "d")]


def test_a_real_grant_lands_through_the_handle(tmp_path):
    if not shutil.which("setfacl"):
        pytest.skip("no setfacl")
    f = tmp_path / "f"
    f.write_text("")
    try:
        tu._setfacl_paths(["-m", "u:daemon:r"], [str(f)], tmp_path)
    except tu.TurnUserUnavailable as e:
        if "not supported" in str(e):
            pytest.skip("no ACLs on this file system")
        raise
    assert "user:daemon:r--" in subprocess.run(["getfacl", "-c", str(f)], capture_output=True, text=True).stdout


def test_harden_closes_the_databases_and_the_workspace_tree(tmp_path, monkeypatch):
    """harden() works on the state dir (NEO_DATA): workspaces, databases,
    web data and phone-call recordings."""
    from neo.core import paths
    for k in ("NEO_STATE_DB", "NEO_STORAGE_DB", "WORKSPACE_BASE", "NEO_HOME"):
        monkeypatch.delenv(k, raising=False)
    monkeypatch.setenv("NEO_DATA", str(tmp_path))
    ws = paths.workspace_base()
    (ws / "thread-a").mkdir(parents=True)
    (ws / "thread-b").mkdir()
    db = Path(paths.state_db_path())
    db.write_text("")
    paths.web_data_dir().mkdir(parents=True)
    (paths.web_data_dir() / "desktop_bridges.json").write_text("{}")
    rec = paths.voice_dir() / "recordings"
    rec.mkdir(parents=True)
    job, www = tmp_path / "jobs" / "someone", tmp_path / "www"
    job.mkdir(parents=True), www.mkdir()
    (tmp_path / "status.json").write_text("{}")
    for p in (tmp_path / "jobs", job, www, tmp_path / "status.json"):
        os.chmod(p, 0o755)
    for p in (ws, ws / "thread-a", ws / "thread-b"):
        os.chmod(p, 0o755)
    os.chmod(db, 0o644)
    changed = tu.harden()
    m = lambda p: stat.S_IMODE(p.stat().st_mode)  # noqa: E731
    assert m(ws) == 0o711
    assert m(ws / "thread-a") == 0o750
    assert m(db) == 0o640
    assert m(paths.web_data_dir() / "desktop_bridges.json") == 0o640
    assert m(rec) == 0o700
    assert m(tmp_path / "jobs") == 0o750              # other people's job logs
    assert m(tmp_path / "status.json") == 0o750
    assert m(www) == 0o755                            # nginx serves this one
    assert len(changed) >= 5
    assert tu.harden() == []                          # once per process


# --- the wrapper + provisioning script ---------------------------------------

def _wrapper(args, env):
    return subprocess.run(["bash", str(ROOT / "tools" / "turn_exec.sh"), *args],
                          capture_output=True, text=True, env=env, timeout=30)


def test_wrapper_refuses_to_run_as_the_worker_or_with_no_account():
    base = {"PATH": os.environ.get("PATH", "/usr/bin")}
    out = _wrapper(["--version"], base)
    assert out.returncode != 0 and "refusing" in out.stderr
    for bad in ("neo", "root"):   # the default service user, and root
        out = _wrapper(["--version"], {**base, tu.ENV_RUN_AS: bad})
        assert out.returncode == 97, out.stderr


def test_wrapper_inner_stage_sets_home_inside_the_workspace_and_execs_the_cli(tmp_path):
    fake = tmp_path / "fake-claude"
    fake.write_text("#!/usr/bin/env bash\necho \"HOME=$HOME ARGS=$* RUN_AS=${ECHO_TURN_RUN_AS:-unset}\"\n")
    fake.chmod(0o755)
    home = tmp_path / "ws" / ".home"
    out = _wrapper(["--inner", "--output-format", "stream-json"],
                   {"PATH": os.environ.get("PATH", "/usr/bin"), tu.ENV_CLI: str(fake),
                    tu.ENV_HOME: str(home), tu.ENV_RUN_AS: "neo-turn-03"})
    assert out.returncode == 0, out.stderr
    assert out.stdout.strip() == f"HOME={home} ARGS=--output-format stream-json RUN_AS=unset"
    assert home.is_dir()


def test_sudo_never_sees_what_a_person_wrote_and_the_cli_gets_it_unchanged(tmp_path):
    """sudo logs its command line; the journal keeps it with each of sudo's lines."""
    sudo, cli = tmp_path / "bin" / "sudo", tmp_path / "cli"
    sudo.parent.mkdir()
    sudo.write_text(f"""#!{sys.executable}
import os, sys
open({str(tmp_path / 'sudo-argv')!r}, "ab").write("\\0".join(sys.argv).encode("utf-8", "surrogateescape"))
env = {{k: v for k, v in os.environb.items() if not v.startswith(b"()")}}   # as sudo does
cmd = sys.argv[sys.argv.index("--") + 1:]
os.execve(cmd[0], cmd, env)
""")
    cli.write_text(f"""#!{sys.executable}
import os, sys
open({str(tmp_path / 'cli-argv')!r}, "wb").write(b"\\0".join(map(os.fsencode, sys.argv[1:])))
print(sorted(k for k in os.environ if k.startswith("NEO_TURN_ARG")))
""")
    sudo.chmod(0o755), cli.chmod(0o755)
    env = {"PATH": f"{sudo.parent}:/usr/bin:/bin", tu.ENV_RUN_AS: "neo-turn-01",
           tu.ENV_CLI: str(cli), tu.ENV_HOME: str(tmp_path / "home")}
    said = [b"-p", b"SAID one\ntwo \t *?[ $HOME `id` \"'", b"", b"() { SAID; }", b"=SAID", b"--inner",
            b"SAID \xff\xfe", "SAID \u6f22\U0001f600".encode(), b"SAID" + b"x" * 100_000,
            *(b"SAID %d" % n for n in range(12)), b""]
    for args in (said, []):
        r = subprocess.run([os.fsencode(ROOT / "tools" / "turn_exec.sh"), *args],
                           env=env, capture_output=True, text=True, timeout=30)
        assert r.returncode == 0, r.stderr
        assert (tmp_path / "cli-argv").read_bytes() == b"\0".join(args)
        assert r.stdout.strip() == "[]"                  # nothing left over for the CLI
    logged = (tmp_path / "sudo-argv").read_bytes()
    assert b"SAID" not in logged and b"turn_exec.sh\0--inner" in logged


def test_provisioning_script_parses_and_refuses_to_run_unprivileged():
    script = ROOT / "tools" / "turn_users_provision.sh"
    assert subprocess.run(["bash", "-n", str(script)]).returncode == 0
    if os.getuid() == 0:
        pytest.skip("root would actually provision")
    out = subprocess.run(["bash", str(script)], capture_output=True, text=True, timeout=30)
    assert out.returncode == 2 and "run as root" in out.stderr
    body = script.read_text()
    assert "visudo -cf" in body and "NOPASSWD:SETENV:" in body
    assert "echo" + "-turns" not in body, "the turn group comes from config"
    assert "--no-create-home" in body and "/usr/sbin/nologin" in body


def test_store_pins_are_tenant_neutral_and_unique():
    from neo.core.storage import Store, ScopedStore
    for name in ("turn_user_for", "assign_turn_user", "list_turn_users"):
        assert name in ScopedStore.SCOPE_SAFE, name
    st = Store(Path(tempfile.mktemp(suffix=".db")))
    assert st.assign_turn_user(HARP, "neo-turn-01")
    assert not st.assign_turn_user(ALEX, "neo-turn-01")   # account taken
    assert not st.assign_turn_user(HARP, "neo-turn-02")   # requester already pinned
    assert st.for_owner(ALEX).turn_user_for(HARP) == "neo-turn-01"
    assert st.list_turn_users() == [{"requester": HARP, "username": "neo-turn-01",
                                     "assigned_at": st.list_turn_users()[0]["assigned_at"]}]
