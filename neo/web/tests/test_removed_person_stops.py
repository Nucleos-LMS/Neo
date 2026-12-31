"""Removing a person stops what Neo was still doing for them.

Signing them out was already done. Their reminders, wakes, scheduled sends,
bots, app schedules, running turn and saved sign-ins carried on. Each clock is
tested twice: set before the removal (the removal ends it) and set after it,
as by a turn that was still finishing (nothing fires). Nothing they own is
deleted, and an admin's invite lets them work again. Real app, invented
people, throwaway database; no model runs and nothing is sent."""
import json
import os
import subprocess
import threading
import sys
import time
from pathlib import Path

import pytest
from starlette.requests import Request

from neo.core import connections as conns
from neo.core import paths as npaths
from neo.core import turn_principal as tp
from neo.domain import bots as B
from neo.domain import bots_loop, org_apps
from neo.web import automations, task_lifecycle
from neo.web.routes import broker
from neo.web.routes import tasks as T
from neo.web.tests.test_removed_member_stays_out import (
    ALIAS, ANN, PAT, _admin, _invite, _make, _remove)

_Thread = threading.Thread     # the app fixture puts a stand-in there
BASE_N = 910_000_000        # no real task or worker has such a number


@pytest.fixture
def app(monkeypatch, tmp_path):
    monkeypatch.setenv("NEO_PRIMARY_USER", ANN)
    monkeypatch.setattr(npaths, "workspace_base", lambda: tmp_path / "ws")
    a = _make(monkeypatch, tmp_path, "org-domain")
    monkeypatch.setenv("NEO_PRIMARY_USER", ANN)
    monkeypatch.setattr(conns, "PRIMARY_USER", ANN, raising=False)
    for k in ("NEO_REQUESTER", "ECHO_REQUESTER", "NEO_TURN_TOKEN"):
        monkeypatch.delenv(k, raising=False)
    with _base(a)._conn() as c:
        c.execute("INSERT OR IGNORE INTO sqlite_sequence (name, seq) VALUES ('tasks', ?)",
                  (BASE_N,))
        c.execute("UPDATE sqlite_sequence SET seq = ? WHERE name = 'tasks'", (BASE_N,))
    # No model, no channel: a started turn is only counted.
    a.state.turns = []
    monkeypatch.setattr(T, "mirror_to_channels", lambda *x, **k: None)
    monkeypatch.setattr(T.threading, "Thread", _thread_spy(a.state.turns))
    return a


def _thread_spy(turns):
    class _T:
        def __init__(self, target=None, name=None, **k):
            self.name = name or getattr(target, "__name__", "")

        def start(self):
            if self.name != "fast-namer":
                turns.append(self.name)

        def join(self, *a):
            pass
    return _T


def _base(app):
    s = app.state.store
    return getattr(s, "_base", s)


def _task(app, owner=PAT, n=1):
    num, _ = _base(app).get_or_create_task(
        thread_ts=f"rm-{owner[0]}-{n}", session_uuid=f"s-{owner}-{n}",
        conversation_id=f"c-{owner}-{n}", local_task_id=f"{owner}{n}",
        user_message="hello", now=int(time.time()), task_kind="dm_claude",
        owner_email=owner)
    return num


def _bodies(app, tn):
    return [m["body"] for m in _base(app).list_vulcan_messages(tn, since_id=0)]


def _status(app, table, rid):
    with _base(app)._conn() as c:
        return c.execute(f"SELECT status FROM {table} WHERE rowid = ?", (rid,)).fetchone()[0]


def _reminder(app, tn, who=PAT, repeat="daily", at=None):
    now = int(time.time())
    return _base(app).create_reminder(
        user_email=who, text="water the plants", next_at=at or now - 60, tz="UTC",
        repeat_rule=repeat, task_number=tn, now=now - 3600)


def _wake(app, tn, who=PAT):
    now = int(time.time())
    return _base(app).create_continuation(
        user_email=who, task_number=tn, directive="carry on",
        deadline_at=now - 5, now=now - 60)


# --- clocks -----------------------------------------------------------------

def test_a_reminder_fires_for_a_member(app):
    """The control: without a removal the same reminder does open a turn."""
    tn = _task(app)
    _reminder(app, tn)
    assert T.poll_reminders(app) == 1
    assert any("water the plants" in b for b in _bodies(app, tn)) and app.state.turns


@pytest.mark.parametrize("when", ["before", "after"])
@pytest.mark.parametrize("threaded", [True, False])
def test_their_reminders_stop(app, when, threaded, monkeypatch):
    told = []
    import neo.core.notify_user as nu
    for name in ("notify", "notify_user", "notify_mention", "persist_inapp"):
        if hasattr(nu, name):
            monkeypatch.setattr(nu, name, lambda *a, **k: told.append(a) or True)
    tn = _task(app)
    if when == "before":
        rid = _reminder(app, tn if threaded else None)
        _remove(app)
        assert _status(app, "reminders", rid) == "canceled"
    else:
        _remove(app)
        rid = _reminder(app, tn if threaded else None)
    before = _bodies(app, tn)
    assert T.poll_reminders(app) == 0
    assert _status(app, "reminders", rid) == "canceled"     # not retried for ever
    assert _bodies(app, tn) == before and not app.state.turns and not told


def test_someone_elses_reminder_in_their_thread_keeps_going(app):
    tn = _task(app)
    rid = _reminder(app, tn, who=ANN)
    _remove(app)
    assert _status(app, "reminders", rid) == "pending"
    assert T.poll_reminders(app) == 1


@pytest.mark.parametrize("when", ["before", "after"])
def test_their_wakes_stop(app, when):
    tn = _task(app)
    if when == "before":
        cid = _wake(app, tn)
    _remove(app)
    if when == "after":
        cid = _wake(app, tn)
    T.poll_continuations(app)
    assert _status(app, "task_continuations", cid) == "canceled"
    assert not app.state.turns and not any("carry on" in b for b in _bodies(app, tn))


@pytest.mark.parametrize("when", ["before", "after"])
def test_their_scheduled_sends_stop(app, when, monkeypatch):
    sent = []
    monkeypatch.setattr(T, "_send_task_draft", lambda **k: sent.append(k) or {"ok": True})
    tn, now = _task(app), int(time.time())

    def arm(who, did):
        _base(app).schedule_draft_send(tn, did, now - 5, created_by=who, now=now - 60)
    if when == "before":
        arm(PAT, "d1")
    arm(ANN, "d2")
    _remove(app)
    if when == "after":
        arm(PAT, "d1")
    T.poll_scheduled_sends(app)
    assert [k["draft_id"] for k in sent] == ["d2"]          # Ann's own still goes
    with _base(app)._conn() as c:
        got = dict(c.execute("SELECT draft_id, status FROM scheduled_draft_sends"))
    assert got == {"d1": "canceled", "d2": "sent"}


def test_their_reply_watches_and_autopilot_stop(app):
    tn, hers = _task(app), _task(app, ANN)
    b, now = _base(app), int(time.time())
    for t, who in ((tn, PAT), (hers, ANN)):
        b.set_self_driving(t, enabled=True)
        b.add_email_reply_watch(conversation_id=f"c-{t}", task_number=t,
                                owner_email=who, subject="x", now=now)
    _remove(app)
    assert [r["task_number"] for r in b.list_self_driving_tasks()] == [hers]
    assert [w["task_number"] for w in b.list_active_email_reply_watches(now=now)] == [hers]


def test_autopilot_switched_on_after_the_removal_does_nothing(app, monkeypatch):
    tn = _task(app)
    _remove(app)
    _base(app).set_self_driving(tn, enabled=True)
    looked = []
    monkeypatch.setattr(T, "_live_worker_ages", lambda n: looked.append(n) or [])
    assert T.poll_self_driving(app) == 0
    assert looked == []


def test_their_bots_stop(app, monkeypatch):
    b = _base(app)
    ticked = []
    monkeypatch.setattr(bots_loop, "tick_bot",
                        lambda s, bot, **k: ticked.append(bot["owner_email"]) or {})
    for who in (ANN, PAT):
        B.set_labs(b, who, True)
        B.ensure_seeded(b, who)
    bots_loop.tick(b)
    assert set(ticked) == {ANN, PAT}
    ticked.clear()
    _remove(app)
    bots_loop.tick(b)
    assert set(ticked) == {ANN}


def test_their_app_schedules_stop_and_the_apps_stay(app, monkeypatch):
    from neo.domain import app_runner
    ran = []

    class R:
        ok, result, error = True, None, None
    monkeypatch.setattr(automations, "_setup_env", lambda: None)
    monkeypatch.setattr(app_runner, "run",
                        lambda slug, requester=None, **k: ran.append(slug) or R())
    monkeypatch.setattr(automations, "land_result", lambda *a: "")
    monkeypatch.setattr(automations, "_due_apps", lambda now: [
        ({"slug": "pats_tool"}, {}), ({"slug": "anns_tool"}, {})])
    for slug, who in (("pats_tool", PAT), ("anns_tool", ANN)):
        org_apps.add_app({"slug": slug, "display_name": slug, "kind": "app",
                          "identity_mode": "personal"},
                         created_by=who, visibility="org")
    automations._run_app_automations()
    assert ran == ["pats_tool", "anns_tool"]
    ran.clear()
    _remove(app)
    automations._run_app_automations()
    assert ran == ["anns_tool"]
    assert org_apps.get_spec("pats_tool") and org_apps.can_view("pats_tool", ANN)
    assert org_apps._owner_of("pats_tool") == PAT           # nothing handed over


# --- turns ------------------------------------------------------------------

def test_no_new_turn_starts_for_them(app):
    """A message written as them (an old channel, a late helper) is kept in
    the thread, and no Neo turn runs on it."""
    tn = _task(app)
    _remove(app)
    task = _base(app).get_task(tn)
    T._run_composer_message(app=app, store=_base(app), task=task,
                            body="do the thing", author=PAT)
    assert "do the thing" in _bodies(app, tn) and not app.state.turns
    assert _base(app).get_task(tn)["status"] != "pending"
    T._run_composer_message(app=app, store=_base(app), task=task,
                            body="Ann here", author=ANN)
    assert app.state.turns                                  # hers does


@pytest.mark.parametrize("with_store", [True, False])
def test_an_outside_model_is_not_called_for_them(app, monkeypatch, with_store):
    from neo.core import agent_loop, runner
    ran = []
    monkeypatch.setattr(agent_loop, "_run_external_turn",
                        lambda *a, **k: ran.append(k["user"]) or runner.RunResult())

    def go(who):
        return agent_loop.run_external_turn(
            model="gpt-5", system_prompt="s", context_prompt="c", user=who,
            store=_base(app) if with_store else None)
    go(PAT)
    assert ran == [PAT]
    _remove(app)
    res = go(PAT)
    assert ran == [PAT] and res.error and not res.final_text
    go(ANN)
    assert ran == [PAT, ANN]


def test_the_claude_door_refuses_them(app):
    from neo.core import spawn_options as so
    _remove(app)
    d = so.auth_env({}, PAT, _base(app))
    assert d.meter == so.REFUSED_METER and d.reason == so.REFUSE_UNKNOWN_REQUESTER


def test_their_running_turn_is_stopped_and_other_peoples_is_not(app, tmp_path):
    mine, shared = _task(app, n=1), _task(app, n=2)
    b, procs = _base(app), {}
    for tn in (mine, shared):
        ws = task_lifecycle.workspace_for(b, b.get_task(tn))
        assert tmp_path in ws.parents
        ws.mkdir(parents=True)
        procs[tn] = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"],
                                     cwd=ws)
    try:
        b.mark_turn_inflight(mine, "p", requester=PAT)
        b.mark_turn_inflight(shared, "p", requester=ANN)     # Ann, in Pat's thread
        _remove(app)
        assert procs[mine].wait(timeout=10) != 0
        assert procs[shared].poll() is None
        assert [r["task_number"] for r in b.list_inflight_turns()] == [shared]
    finally:
        for p in procs.values():
            p.kill()
            p.wait()


def test_a_job_left_running_in_their_thread_is_stopped(app, tmp_path):
    """A detached job has no turn in flight: found by where it runs."""
    tn = _task(app)
    b = _base(app)
    ws = task_lifecycle.workspace_for(b, b.get_task(tn))
    (ws / "sub").mkdir(parents=True)
    p = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"],
                         cwd=ws / "sub")
    try:
        _remove(app)
        assert p.wait(timeout=10) != 0
    finally:
        p.kill()
        p.wait()


def _req(token, path="/internal/broker/inbox-draft"):
    return Request({"type": "http", "method": "POST", "path": path, "query_string": b"",
                    "headers": [(tp.HEADER.lower().encode(), token.encode())],
                    "server": ("testserver", 80), "scheme": "http"})


def test_a_turn_token_minted_before_is_refused_everywhere(app):
    from starlette.testclient import TestClient
    tn, b = _task(app), _base(app)
    tok = tp.mint(tn, PAT)
    assert broker.turn_principal(_req(tok), b, tn)[1] is None
    c = TestClient(app, base_url="https://testserver", client=("127.0.0.1", 5000))
    assert c.get(f"/api/tasks/{tn}", headers={tp.HEADER: tok}).status_code == 200
    _remove(app)
    p, err = broker.turn_principal(_req(tok), b, tn)
    assert p is None and err.status_code == 403
    assert json.loads(err.body)["error"] == "requester_removed"
    assert c.get(f"/api/tasks/{tn}", headers={tp.HEADER: tok}).status_code in (401, 403)


# --- saved sign-ins ---------------------------------------------------------

def _file(app, who, name="ms_graph_token.json"):
    d = conns.user_creds_dir(who)
    d.mkdir(parents=True, exist_ok=True)
    (d / name).write_text(json.dumps({"access_token": "invented"}))
    return d / name


def test_their_saved_sign_ins_stay_on_disk_and_cannot_be_used(app):
    f = _file(app, PAT)
    assert conns.credentials_for(PAT, "ms_graph").available
    _remove(app)
    g = conns.credentials_for(PAT, "ms_graph")
    assert not g.available and "removed" in g.deny_reason
    assert f.exists()                                       # no data deleted


def test_a_yes_to_a_shared_sign_in_ends_with_them(app):
    b = _base(app)
    Path(os.environ["NEO_CREDS_DIR"]).mkdir(parents=True, exist_ok=True)
    (Path(os.environ["NEO_CREDS_DIR"]) / "clickup_token.json").write_text('{"api_key":"x"}')
    b.grant_connection(ANN, PAT, "clickup", granted_by=ANN)
    assert b.connection_granted(PAT, ANN, "clickup")
    _remove(app)
    assert not b.connection_granted(PAT, ANN, "clickup")
    _invite(app)
    assert not b.connection_granted(PAT, ANN, "clickup")    # Ann is asked again


def test_their_other_sign_in_address_stops_too(app):
    b = _base(app)
    b.add_alias(ALIAS, PAT, source="self-link")
    rid = _reminder(app, _task(app), who=ALIAS)
    _remove(app)
    assert _status(app, "reminders", rid) == "canceled"


# --- and back ---------------------------------------------------------------

def test_invited_back_they_work_again_and_old_clocks_stay_off(app):
    tn = _task(app)
    _file(app, PAT)
    old = _reminder(app, tn)
    _remove(app)
    _invite(app)
    assert T.poll_reminders(app) == 0 and _status(app, "reminders", old) == "canceled"
    new = _reminder(app, tn)
    assert T.poll_reminders(app) == 1 and _status(app, "reminders", new) == "pending"
    assert app.state.turns
    assert conns.credentials_for(PAT, "ms_graph").available
    assert broker.turn_principal(_req(tp.mint(tn, PAT)), _base(app), tn)[1] is None


def test_nothing_of_theirs_is_deleted(app):
    tn = _task(app)
    _reminder(app, tn)
    _wake(app, tn)
    b = _base(app)

    def counts():
        with b._conn() as c:
            return {t: c.execute(f"SELECT COUNT(*) FROM {t}").fetchone()[0]
                    for t in ("tasks", "vulcan_thread_messages", "reminders", "task_continuations")}
    before = counts()
    _remove(app)
    assert counts() == before and b.get_task(tn)["owner_email"] == PAT


def test_the_removal_holds_when_stopping_the_work_fails(app, monkeypatch):
    """The gates are the authority; a stop that fails does not undo or 500."""
    from neo.web import cut_access as ca
    tn = _task(app)
    rid = _reminder(app, tn)

    def boom(*a, **k):
        raise RuntimeError("disk full")
    monkeypatch.setattr(ca, "stop_work", boom, raising=False)
    _remove(app)
    assert T.poll_reminders(app) == 0 and _status(app, "reminders", rid) == "canceled"
    assert not app.state.turns


# --- found by the review ------------------------------------------------------

def test_only_what_was_started_for_them_is_stopped(app):
    """A turn marks everything it starts with who it was for."""
    b = _base(app)
    anns, pats, anns2 = _task(app, ANN, 1), _task(app, PAT, 2), _task(app, ANN, 3)

    def job(tn, who):
        ws = task_lifecycle.workspace_for(b, b.get_task(tn))
        ws.mkdir(parents=True, exist_ok=True)
        env = {k: v for k, v in os.environ.items() if not k.endswith("_REQUESTER")}
        return subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"],
                                cwd=ws, env={**env, **({"NEO_REQUESTER": who} if who else {})})
    b.mark_turn_inflight(anns, "p", requester=PAT)       # Pat's turn, Ann's thread
    ann = [job(anns, ANN), job(anns, ""), job(pats, ANN), job(anns2, ANN)]
    pat = [job(anns, PAT), job(pats, PAT), job(pats, ""), job(anns2, PAT)]
    try:
        _remove(app)
        assert [p.wait(timeout=10) != 0 for p in pat] == [True] * 4
        assert [p.poll() for p in ann] == [None] * 4
    finally:
        for p in ann + pat:
            p.kill()
            p.wait()


def test_a_yes_they_gave_does_not_come_back_with_them(app):
    b = _base(app)
    cy = "cy@example.com"
    org_apps.add_app({"slug": "pats_tool", "display_name": "Tool", "kind": "api_key",
                      "identity_mode": "org", "api_base_url": "https://api.example.com"},
                     created_by=PAT, visibility="org")
    f = conns.org_credential_file("pats_tool")
    f.parent.mkdir(parents=True, exist_ok=True)
    f.write_text('{"api_key": "invented"}')
    b.add_invited_user(cy, role="member", allow_external_elevated=True)
    b.grant_connection(PAT, cy, "pats_tool", granted_by=PAT,
                       app_mark=org_apps._stamp_mark("pats_tool"))
    assert conns.shared_use_approved(cy, "pats_tool")
    _remove(app)
    _invite(app)
    assert conns.connection_approvers("pats_tool") == [PAT]
    assert not conns.shared_use_approved(cy, "pats_tool")


def test_their_bots_wait_for_them_to_press_resume(app):
    b = _base(app)
    B.set_labs(b, PAT, True)
    B.ensure_seeded(b, PAT)
    _remove(app)
    _invite(app)
    mine = B._rows(b, "SELECT * FROM bots WHERE owner_email = ?", (PAT,))
    assert mine and {r["state"] for r in mine} == {"paused"}


# --- turns that run as an OS account of their own ---------------------------

def _pool_account(app, monkeypatch, tmp_path, pids, sudo=None):
    """Pat's turns run as a pool account. This box may not become another
    account, so a stand-in for sudo runs the real wrapper's second half, and
    the processes are the test's own children."""
    from neo.core import turn_user as tu
    _base(app).assign_turn_user(PAT, "neo-turn-99")
    monkeypatch.setattr(tu, "ROOT_STOP", tmp_path / "none")     # the real one is this server's
    b = tmp_path / "bin"
    b.mkdir(exist_ok=True)
    # Behind it a crontab of the test's own, and only there the account's name:
    # the wrapper refuses to touch the crontab of whoever really runs this.
    inner = tmp_path / "inner"
    inner.mkdir(exist_ok=True)
    tab = tmp_path / "tab"
    for d, name, body in (
            (inner, "crontab", f'[ "$1" = -l ] && exec cat "{tab}"\ncat > "{tab}.new" '
                               f'&& mv "{tab}.new" "{tab}"\n'),
            (inner, "id", "echo neo-turn-99\n"),
            (b, "sudo", sudo or (
                'echo "$@" >> "$(dirname "$0")/calls"\n'
                # These reach a whole account, here the one of whoever runs the test.
                'case "$*" in *--inner-any*|*--inner-stop-all*) exit 0 ;; esac\n'
                'while [ "$1" != -- ]; do shift; done; shift\n'
                f'PATH="{inner}:$PATH" exec "$@"\n'))):
        (d / name).write_text("#!/bin/bash\n" + body)
        (d / name).chmod(0o755)
    if not tab.exists():
        tab.write_text("")
    monkeypatch.setenv("PATH", f"{b}:{os.environ['PATH']}")
    alive = lambda p: Path(f"/proc/{p.pid}/stat").exists() and p.poll() is None  # noqa: E731
    monkeypatch.setattr(tu, "account_pids", lambda name: [
        p.pid for p in pids if name == "neo-turn-99" and alive(p)], raising=False)
    # What this process sees of another account's: nothing.
    ids = {p.pid for p in pids}
    for fn, nothing in (("_proc_cwd", None), ("process_requester", "")):
        real = getattr(task_lifecycle, fn)
        monkeypatch.setattr(task_lifecycle, fn, lambda pid, real=real, nothing=nothing:
                            nothing if int(pid) in ids else real(pid))
    return b / "calls"


STUBBORN = ("import signal, time; signal.signal(signal.SIGTERM, signal.SIG_IGN); "
            "print('up', flush=True); time.sleep(60)")


def test_what_runs_as_their_own_account_is_stopped(app, monkeypatch, tmp_path):
    tn, b = _task(app), _base(app)
    ws = task_lifecycle.workspace_for(b, b.get_task(tn))
    ws.mkdir(parents=True)
    ps = [subprocess.Popen([sys.executable, "-c", STUBBORN], cwd=ws,
                           stdout=subprocess.PIPE) for _ in range(2)]
    try:
        assert all(p.stdout.readline() for p in ps)
        calls = _pool_account(app, monkeypatch, tmp_path, ps)
        b.mark_turn_inflight(tn, "p", requester=PAT)
        _remove(app)
        assert [p.wait(timeout=5) for p in ps] == [-9, -9]
        assert "-u neo-turn-99 -- " in calls.read_text()
        assert not b.list_inflight_turns()
    finally:
        for p in ps:
            p.kill()
            p.wait()
            p.stdout.close()


def test_an_admin_hears_when_their_account_could_not_be_stopped(app, monkeypatch, tmp_path):
    from neo.web import cut_access
    p = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"])
    try:
        _pool_account(app, monkeypatch, tmp_path, [p], sudo="echo no >&2; exit 1\n")
        with pytest.raises(Exception, match="could not stop neo-turn-99"):
            cut_access.stop_work(_base(app), PAT, grace=0)
        assert p.poll() is None
    finally:
        p.kill()
        p.wait()


def test_only_a_turn_account_can_be_stopped(monkeypatch):
    import pwd

    from neo.core import turn_user as tu
    monkeypatch.setattr(subprocess, "run", lambda *a, **k: pytest.fail("signalled"))
    for name in ("root", npaths.service_user(), pwd.getpwuid(os.getuid()).pw_name):
        with pytest.raises(tu.TurnUserUnavailable):
            tu.stop_account(name)


def test_the_process_list_is_read_by_account():
    """Read only: this account's own processes, not another's, no finished one."""
    import pwd

    from neo.core import turn_user as tu
    p = subprocess.Popen([sys.executable, "-c", "pass"])
    q = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"])
    try:
        os.waitid(os.P_PID, p.pid, os.WEXITED | os.WNOWAIT)     # ended, not yet collected
        mine = tu.account_pids(pwd.getpwuid(os.getuid()).pw_name)
        assert q.pid in mine and p.pid not in mine
        if os.getuid():
            assert 1 not in mine and 1 in tu.account_pids("root")
    finally:
        q.kill()
        q.wait()
        p.wait()


@pytest.mark.parametrize("args", [
    ["HUP", "{pid}"], ["KILL", "-1"], ["KILL", "0"], ["KILL", "1"], ["KILL", "{pid}", "x"],
    ["KILL", "{pid}", ""], ["KILL", "0{pid}"], ["KILL", "-{pid}"], ["-9", "{pid}"], []])
def test_the_wrapper_signals_only_plain_process_numbers(args):
    """Checked before anything is signalled, so a bad list signals nobody.
    `kill` is a shell function here: nothing could be signalled if a check failed."""
    wrapper = Path(__file__).resolve().parents[3] / "tools" / "turn_exec.sh"
    env = {"PATH": os.environ["PATH"], "BASH_FUNC_kill%%": '() { echo "signalled $*"; }'}
    argv = [a.format(pid=4242) for a in args]
    r = subprocess.run([str(wrapper), "--inner-stop", *argv], env=env,
                       capture_output=True, text=True)
    assert r.returncode == 96 and "signalled" not in r.stdout
    ok = subprocess.run([str(wrapper), "--inner-stop", "TERM", "4242", "4243"], env=env,
                        capture_output=True, text=True)
    assert ok.returncode == 0
    assert ok.stdout.split("\n")[:2] == ["signalled -s TERM 4242", "signalled -s TERM 4243"]


# --- jobs that were queued and have not started -----------------------------

@pytest.mark.parametrize("where", ["service", "thread"])
def test_their_queued_job_does_not_start(app, monkeypatch, tmp_path, where):
    from tools import detach
    monkeypatch.setattr(npaths, "jobs_dir", lambda: tmp_path / "jobs")
    root = (tmp_path / "jobs" if where == "service"
            else tmp_path / "ws" / "t1" / ".home" / ".echo-jobs")
    sp = root / "spool"
    sp.mkdir(parents=True)
    for name, who, state in (("pats", PAT, "queued"), ("anns", ANN, "queued"),
                             ("ran", PAT, "running")):
        jd = root / name
        jd.mkdir()
        (jd / "job.json").write_text(json.dumps(
            {"name": name, "requester": who, "state": state, "created_at": int(time.time())}))
        (sp / f"1-{name}.json").write_text(json.dumps({"job_dir": str(jd)}))
    (sp / "2-broken.json").write_text("{")
    _remove(app)
    started = []
    monkeypatch.setattr(detach, "_spool_dir", lambda: sp)
    monkeypatch.setattr(detach, "_start", lambda jd: started.append(jd.name) or 1)
    monkeypatch.setattr(detach, "_pid_alive", lambda pid: True)
    for name in ("_flush_wakes", "_run_auth_canary", "_drop_store"):
        if hasattr(detach, name):
            monkeypatch.setattr(detach, name, lambda *a, **k: None)
    detach.cmd_spool()
    assert started == ["anns"]
    assert (sp / "1-pats.json.removed").exists() and (sp / "1-ran.json").exists()
    assert (root / "pats" / "job.json").exists()            # nothing is deleted


def _spool(tmp_path, monkeypatch):
    monkeypatch.setattr(npaths, "jobs_dir", lambda: tmp_path / "jobs")
    root = tmp_path / "ws" / "t1" / ".home" / ".echo-jobs"
    (root / "spool").mkdir(parents=True)
    return root


def _queued(root, name, who=PAT):
    jd = root / name
    jd.mkdir()
    (jd / "job.json").write_text(json.dumps({"requester": who, "state": "queued"}))
    (root / "spool" / f"5-{name}.json").write_text(json.dumps({"job_dir": str(jd)}))


@pytest.mark.parametrize("trap", ["pipe", "pipe behind it", "a list", "a list behind it",
                                  "deep", "endless", "a number"])
def test_a_trap_in_their_queue_does_not_hold_up_the_removal(app, monkeypatch, tmp_path, trap):
    """They can write what is in their own queue."""
    from neo.web import cut_access
    root = _spool(tmp_path, monkeypatch)
    first = root / "spool" / "1-trap.json"
    if trap.endswith("behind it"):
        (root / "trap").mkdir()
        first.write_text(json.dumps({"job_dir": str(root / "trap")}))
        first = root / "trap" / "job.json"
    if trap.startswith("pipe"):
        os.mkfifo(first)
    elif trap == "endless":
        first.symlink_to("/dev/zero")
    else:
        first.write_text({"deep": "[" * 200_000, "a number": '{"job_dir": 7}'}.get(trap, "[]"))
    _queued(root, "real")
    if trap == "endless" and not hasattr(cut_access, "_read_object"):
        pytest.fail("reads without end")        # would fill this machine's memory
    out = []
    t = _Thread(target=lambda: out.append(
        cut_access._set_jobs_aside(_base(app), [PAT])), daemon=True)
    t.start()
    t.join(5)
    stuck = t.is_alive()
    if stuck:       # let the thread go: open the other end
        os.close(os.open(first, os.O_WRONLY | os.O_NONBLOCK))
        t.join(5)
    assert not stuck and out == [None]
    assert (root / "spool" / "5-real.json.removed").exists()


def test_their_account_is_stopped_before_its_queues_are_read(app, monkeypatch):
    from neo.web import cut_access
    seen = []
    for fn in ("_stop_accounts", "_set_jobs_aside", "_stop_running", "_close_requests"):
        monkeypatch.setattr(cut_access, fn, lambda *a, fn=fn: seen.append(fn))
    cut_access.stop_work(_base(app), PAT, grace=0)
    assert seen.index("_stop_accounts") < seen.index("_set_jobs_aside")
    assert seen[-1] == "_close_requests"        # an answer that came in late


def test_their_own_timetable_is_switched_off(app, monkeypatch, tmp_path):
    calls = _pool_account(app, monkeypatch, tmp_path, [])
    tab = tmp_path / "tab"
    tab.write_text("# mine\nMAILTO=x\n* * * * * run 50% it\n\n  @reboot other\n")
    _remove(app)
    assert tab.read_text() == ("# mine\n#removed# MAILTO=x\n#removed# * * * * * run 50% it\n\n"
                               "#removed#   @reboot other\n")
    assert "--inner-cron-off neo-turn-99" in calls.read_text()


def test_only_the_named_accounts_timetable_is_touched(tmp_path):
    """Run by anybody else it does nothing: `crontab` here only tells."""
    (tmp_path / "crontab").write_text(f"#!/bin/sh\ntouch {tmp_path}/touched\n")
    (tmp_path / "crontab").chmod(0o755)
    wrapper = Path(__file__).resolve().parents[3] / "tools" / "turn_exec.sh"
    env = {"PATH": f"{tmp_path}:{os.environ['PATH']}"}
    for args in ([], [""], ["neo-turn-99"], ["root"]):
        r = subprocess.run([str(wrapper), "--inner-cron-off", *args], env=env,
                           capture_output=True, text=True)
        assert r.returncode == 95 and not (tmp_path / "touched").exists()


def test_a_server_that_hides_processes_is_not_taken_for_an_empty_one(monkeypatch):
    import builtins
    import pwd

    from neo.core import turn_user as tu
    real = builtins.open

    def hidden(p, *a, **k):
        if str(p) == "/proc/1/status":
            raise PermissionError(p)
        return real(p, *a, **k)
    monkeypatch.setattr(builtins, "open", hidden)
    with pytest.raises(tu.TurnUserUnavailable, match="hides"):
        tu.account_pids(pwd.getpwuid(os.getuid()).pw_name)


@pytest.mark.parametrize("fails", [True, False])
def test_the_admins_page_is_told_when_work_could_not_be_stopped(app, monkeypatch, fails):
    from neo.web import cut_access as ca
    if fails:
        monkeypatch.setattr(ca, "stop_work", lambda *a, **k: 1 / 0)
    else:
        monkeypatch.setattr(ca, "stop_work", lambda *a, **k: None)
    r = _admin(app).delete(f"/api/org/members/{PAT}")
    assert r.status_code == 200 and _base(app).get_user(PAT) is None
    out = r.json()
    assert out["ok"] is True and bool(out.get("warning")) is fails


def test_an_account_that_holds_the_wrapper_up_is_stopped_all_the_same(app, monkeypatch, tmp_path):
    """The wrapper's second half runs as their account, so they can freeze it,
    and sudo belongs to root, so nobody here can kill it."""
    from neo.core import turn_user as tu
    p = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"])
    held = tmp_path / "held"
    _pool_account(app, monkeypatch, tmp_path, [p], sudo=(
        'case "$*" in *--inner-any*|*--inner-stop-all*) exit 0;; esac\n'
        f'case "$*" in *cron-off*) echo $$ >> "{held}"; exec sleep 40;; esac\n'
        'while [ "$1" != -- ]; do shift; done; shift; exec "$@"\n'))
    monkeypatch.setattr(tu, "WRAPPER_SECS", 1.0, raising=False)

    def refused(self, *a):
        raise PermissionError("not ours")
    out = []

    def go():
        try:
            out.append(tu.stop_account("neo-turn-99", grace=1))
        except Exception as e:  # noqa: BLE001
            out.append(e)
    try:
        with monkeypatch.context() as mp:
            mp.setattr(subprocess.Popen, "kill", refused)
            t = _Thread(target=go, daemon=True)
            t.start()
            t.join(12)
        assert out and "no answer" in str(out[0])       # it ends, and says so
        assert p.wait(timeout=5) == -15
    finally:
        for pid in held.read_text().split():            # the sleeps started above
            if Path(f"/proc/{pid}/comm").exists() and Path(
                    f"/proc/{pid}/comm").read_text() == "sleep\n":
                os.kill(int(pid), 9)
        p.poll() is None and p.kill()
        p.wait()


def test_a_timetable_written_back_while_stopping_is_switched_off_again(
        app, monkeypatch, tmp_path):
    from neo.core import turn_user as tu
    p = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"])
    try:
        _pool_account(app, monkeypatch, tmp_path, [p])
        tab, look = tmp_path / "tab", tu.account_pids

        def looked(name):       # it writes its line back as long as it runs
            got = look(name)
            if got:
                tab.write_text("* * * * * again\n")
            return got
        monkeypatch.setattr(tu, "account_pids", looked)
        tu.stop_account("neo-turn-99", grace=1)
        assert p.wait(timeout=5) == -15 and tab.read_text() == "#removed# * * * * * again\n"
    finally:
        p.poll() is None and p.kill()
        p.wait()


def test_a_stuffed_queue_does_not_hold_up_the_removal(app, monkeypatch, tmp_path):
    """Out of time: what is their account's is set aside unread, the rest is
    said. Another member's entries are not even opened."""
    from neo.core import turn_user as tu
    from neo.web import cut_access
    root = _spool(tmp_path, monkeypatch)
    _queued(root, "real")
    monkeypatch.setattr(cut_access, "_QUEUES_SECS", -1.0, raising=False)
    with pytest.raises(RuntimeError, match="1 queued"):
        cut_access._set_jobs_aside(_base(app), [PAT])
    monkeypatch.setattr(cut_access.os, "getuid", lambda: 4_000_000_001)
    cut_access._set_jobs_aside(_base(app), [PAT])           # somebody else's now
    assert (root / "spool" / "5-real.json").exists()
    _base(app).assign_turn_user(PAT, "neo-turn-99")
    import types
    monkeypatch.setattr(tu.pwd, "getpwnam", lambda n: types.SimpleNamespace(
        pw_uid=(root / "spool").stat().st_uid))
    monkeypatch.setattr(cut_access, "_read_object", lambda p: pytest.fail("read"),
                        raising=False)
    cut_access._set_jobs_aside(_base(app), [PAT])
    assert (root / "spool" / "5-real.json.removed").exists()


@pytest.mark.parametrize("own_account", [True, False])
def test_a_job_made_too_long_to_read_is_not_passed_over(app, monkeypatch, tmp_path, own_account):
    import types

    from neo.core import turn_user as tu
    from neo.web import cut_access
    root = _spool(tmp_path, monkeypatch)
    _queued(root, "real")
    with open(root / "real" / "job.json", "a") as fh:
        fh.write(" " * 1_100_000)
    if own_account:
        _base(app).assign_turn_user(PAT, "neo-turn-99")
        monkeypatch.setattr(tu.pwd, "getpwnam", lambda n: types.SimpleNamespace(
            pw_uid=os.getuid()))
        cut_access._set_jobs_aside(_base(app), [PAT])
        assert (root / "spool" / "5-real.json.removed").exists()
    else:
        with pytest.raises(RuntimeError, match="1 queued"):
            cut_access._set_jobs_aside(_base(app), [PAT])


def test_a_process_whose_first_thread_ended_still_counts():
    import pwd

    from neo.core import turn_user as tu
    p = subprocess.Popen([sys.executable, "-c", (
        "import ctypes, threading, time\n"
        "threading.Thread(target=time.sleep, args=(60,)).start()\n"
        "print('up', flush=True)\n"
        "ctypes.CDLL(None).pthread_exit(None)\n")], stdout=subprocess.PIPE)
    try:
        assert p.stdout.readline()
        end = time.monotonic() + 10
        while time.monotonic() < end and "State:\tZ" not in Path(
                f"/proc/{p.pid}/status").read_text():
            time.sleep(0.05)
        assert "State:\tZ" in Path(f"/proc/{p.pid}/status").read_text()
        assert p.poll() is None
        assert p.pid in tu.account_pids(pwd.getpwuid(os.getuid()).pw_name)
    finally:
        p.kill()
        p.wait()
        p.stdout.close()


# --- turns that were waiting ------------------------------------------------

@pytest.mark.parametrize("thread_of", [PAT, ANN])
def test_a_message_still_waiting_when_they_are_removed_gets_no_turn(
        app, monkeypatch, thread_of):
    """The sweep picks up messages nobody answered (a restart, a full server).
    It may look at theirs, also in somebody else's thread, but every turn asks
    who is paying and for whom: not for them, and not as the thread's owner."""
    from neo.core import spawn_options as so
    base, tn = _base(app), _task(app, owner=thread_of)
    base.append_vulcan_message(task_number=tn, author=PAT, source="vulcan",
                               body="still waiting", now=int(time.time()) - 120)
    asked, real = [], so.auth_env

    def door(env, requester=None, store=None, **k):
        d = real(env, requester, store, **k)
        asked.append((requester, d.authorized))
        return so._refused({}, "test: nothing is started", requester=requester)
    monkeypatch.setattr(so, "auth_env", door)
    monkeypatch.setattr(T, "_COMPOSER_RUN_SYNC", True)
    monkeypatch.setattr(T, "_live_worker_ages", lambda n: [])

    _remove(app)
    T.reap_unanswered_web_runs(app, skip_recent_pending_secs=0)
    assert not [a for a in asked if a[1]], asked
    assert {a[0] for a in asked} <= {PAT}
    asked.clear()
    base.append_vulcan_message(task_number=tn, author=ANN, source="vulcan",
                               body="Ann asks", now=int(time.time()) - 90)
    T.reap_unanswered_web_runs(app, skip_recent_pending_secs=0)
    assert asked and {a[0] for a in asked} == {ANN}
