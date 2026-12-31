"""Work left running in a thread stops with the thread and with the person,
and nobody is told it stopped when it did not.

Two kinds were missed: a process whose first thread has ended (it looks empty
to whoever asks only the process itself), and what runs under a turn account of
its own (the service can neither look into it nor signal it)."""
from __future__ import annotations

import os
import signal
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest

from neo.web import task_lifecycle
from neo.web.tests.test_removed_person_stops import (  # noqa: F401 - app is the fixture
    ANN, PAT, STUBBORN, _Thread, _base, _pool_account, _task, app)

WRAPPER = Path(__file__).resolve().parents[3] / "tools" / "turn_exec.sh"
HEADLESS = (
    "import ctypes, threading, time\n"
    "threading.Thread(target=time.sleep, args=(60,)).start()\n"
    "print('up', flush=True)\n"
    "ctypes.CDLL(None).pthread_exit(None)\n")


@pytest.fixture()
def start(request):
    ps = []

    def go(code, cwd, requester=PAT, args=()):
        env = {**os.environ, "NEO_REQUESTER": requester}
        env.pop("ECHO_REQUESTER", None)
        p = subprocess.Popen([sys.executable, "-c", code, *args], cwd=cwd, env=env,
                             stdout=subprocess.PIPE)
        ps.append(p)
        assert p.stdout.readline()
        if code is HEADLESS:
            end = time.monotonic() + 10
            while "State:\tZ" not in Path(f"/proc/{p.pid}/status").read_text():
                assert time.monotonic() < end
                time.sleep(0.05)
        return p
    yield go
    for p in ps:
        p.kill()
        p.wait()
        p.stdout.close()


def _folder(app, tn):
    b = _base(app)
    ws = task_lifecycle.workspace_for(b, b.get_task(tn))
    ws.mkdir(parents=True, exist_ok=True)
    return ws


# --- the first thread has ended ---------------------------------------------

def test_it_still_shows_its_folder_command_and_person(app, start):
    ws = _folder(app, _task(app))
    p = start(HEADLESS, ws)
    assert task_lifecycle._proc_cwd(p.pid) == str(ws.resolve())
    assert task_lifecycle._proc_argv(p.pid)[1] == "-c"
    assert task_lifecycle.process_requester(p.pid) == PAT


def test_removing_the_person_stops_it(app, start):
    from neo.web import cut_access
    p = start(HEADLESS, _folder(app, _task(app)))
    other = start(HEADLESS, _folder(app, _task(app, owner=ANN, n=2)), ANN)
    cut_access.stop_work(_base(app), PAT, grace=0.2)
    assert p.wait(timeout=5) in (-signal.SIGTERM, -signal.SIGKILL)
    assert other.poll() is None


def test_their_job_in_somebody_elses_thread_stops_too(app, start):
    """Only the environment says whose it is there."""
    from neo.web import cut_access
    ws = _folder(app, _task(app, owner=ANN))
    p, anns = start(HEADLESS, ws), start(HEADLESS, ws, ANN)
    cut_access.stop_work(_base(app), PAT, grace=0.2)
    assert p.wait(timeout=5) in (-signal.SIGTERM, -signal.SIGKILL)
    assert anns.poll() is None


def test_archiving_the_thread_stops_it(app, start):
    b, tn = _base(app), _task(app)
    p = start(HEADLESS, _folder(app, tn))
    got = task_lifecycle.stop_task_work(b, b.get_task(tn), grace=0.2)
    assert p.wait(timeout=5) in (-signal.SIGTERM, -signal.SIGKILL)
    assert "not_stopped" not in got


def test_the_stop_button_finds_a_worker_like_that(app, start):
    from neo.web.routes import tasks as T
    tn = _task(app)
    p = start(HEADLESS, _folder(app, tn), args=("neo.web.neo_worker", str(tn)))
    assert [pid for pid, _age in T._live_worker_ages(tn)] == [p.pid]


def test_a_finished_process_is_not_taken_for_a_running_one(app, start):
    """An ended child nobody has collected yet has nothing left to show."""
    ws = _folder(app, _task(app))
    p = start("print('up', flush=True)", ws)
    end = time.monotonic() + 5
    while "State:\tZ" not in Path(f"/proc/{p.pid}/status").read_text():
        assert time.monotonic() < end
        time.sleep(0.05)
    assert task_lifecycle._proc_cwd(p.pid) is None


def test_what_a_stopped_process_starts_again_stops_too(app, start):
    b, tn = _base(app), _task(app)
    ws = _folder(app, tn)
    again = ("import signal, subprocess, sys, time\n"
             "def go(*a):\n"
             "    subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)'],"
             " start_new_session=True, stdout=subprocess.DEVNULL)\n"
             "    sys.exit()\n"
             "signal.signal(signal.SIGTERM, go)\n"
             "print('up', flush=True)\n"
             "time.sleep(60)\n")
    p = start(again, ws)
    got = task_lifecycle.stop_task_work(b, b.get_task(tn), grace=3)
    assert p.wait(timeout=5) == 0           # it did start another
    assert task_lifecycle.task_processes(tn, ws) == [] and "not_stopped" not in got


def test_a_borrowed_worker_name_is_not_believed(app, start, monkeypatch):
    """Any account may call its process a worker for any thread."""
    from neo.web.routes import tasks as T
    b, tn = _base(app), _task(app)
    p = start(STUBBORN, "/", args=("neo.web.neo_worker", str(tn)))
    assert p.pid in task_lifecycle.task_processes(tn, None)
    real = os.stat
    monkeypatch.setattr(os, "stat", lambda path, *a, **k: (
        os.stat_result((0, 0, 0, 0, os.getuid() + 1, 0, 0, 0, 0, 0))
        if str(path) == f"/proc/{p.pid}" else real(path, *a, **k)))
    assert "not_stopped" not in task_lifecycle.stop_task_work(b, b.get_task(tn), grace=0)
    assert T._live_worker_ages(tn) == [] and p.poll() is None


# --- an account of their own ------------------------------------------------

@pytest.fixture()
def own_account(app, monkeypatch, tmp_path):
    from neo.core import turn_user as tu
    monkeypatch.setattr(tu, "enabled", lambda: True)
    monkeypatch.setattr(tu, "pool", lambda: ["neo-turn-99"])

    def go(ps, sudo=None):
        return _pool_account(app, monkeypatch, tmp_path, ps, sudo=sudo)
    return go


@pytest.mark.parametrize("code", [STUBBORN, HEADLESS], ids=["stubborn", "headless"])
def test_only_the_archived_threads_work_stops(app, start, own_account, code):
    b, tn, tn2 = _base(app), _task(app), _task(app, n=2)
    ws, ws2 = _folder(app, tn), _folder(app, tn2)
    (ws / "sub").mkdir()
    near = ws.with_name(ws.name + "0")     # begins with the same name
    near.mkdir()
    here = [start(code, ws), start(code, ws / "sub")]
    elsewhere = [start(code, ws2), start(code, near)]
    own_account(here + elsewhere)
    got = task_lifecycle.stop_task_work(b, b.get_task(tn), grace=0.2)
    assert all(p.wait(timeout=5) < 0 for p in here)
    assert [p.poll() for p in elsewhere] == [None, None]
    assert "not_stopped" not in got


def test_an_account_with_nothing_running_is_left_alone(app, own_account):
    b, tn = _base(app), _task(app)
    calls = own_account([])
    assert "not_stopped" not in task_lifecycle.stop_task_work(b, b.get_task(tn), grace=0)
    assert not calls.exists()


def test_an_account_that_stalls_holds_up_only_its_own_threads(app, start, own_account):
    """Asked only where its person has a part: owner, shared with, or wrote."""
    b, anns = _base(app), _task(app, owner=ANN)
    p = start(STUBBORN, _folder(app, anns))
    own_account([p], sudo=BROKEN)
    assert "not_stopped" not in task_lifecycle.stop_task_work(b, b.get_task(anns), grace=0)
    b.append_vulcan_message(task_number=anns, author=PAT, source="web", body="hi", now=1)
    assert "not_stopped" in task_lifecycle.stop_task_work(b, b.get_task(anns), grace=0)


def test_an_account_that_is_nobodys_is_asked_too(app, start, own_account, monkeypatch):
    """Neo's own jobs may get one; it belongs to no person in the thread."""
    b, tn = _base(app), _task(app, owner=ANN)
    p = start(STUBBORN, _folder(app, tn))
    own_account([p])
    monkeypatch.setattr(type(b), "list_turn_users", lambda self: [
        {"requester": "system:sweep", "username": "neo-turn-99", "assigned_at": 1}])
    task_lifecycle.stop_task_work(b, b.get_task(tn), grace=0.2)
    assert p.wait(timeout=5) == -signal.SIGKILL


BROKEN = "echo no >&2; exit 1\n"


def test_when_it_cannot_be_stopped_nothing_is_purged(app, start, own_account):
    b, tn = _base(app), _task(app)
    ws = _folder(app, tn)
    (ws / "file.txt").write_text("kept")
    p = start(STUBBORN, ws)
    own_account([p], sudo=BROKEN)
    with pytest.raises(task_lifecycle.StillRunning, match="The thread was not deleted"):
        task_lifecycle.purge_task(b, b.get_task(tn), grace=0)
    assert b.get_task(tn) and (ws / "file.txt").read_text() == "kept"
    assert p.poll() is None


@pytest.mark.parametrize("action,done", [("archive", True), ("delete", True), ("purge", False)])
def test_many_at_once_say_so_too(app, start, own_account, action, done):
    b, tn = _base(app), _task(app)
    own_account([start(STUBBORN, _folder(app, tn))], sudo=BROKEN)
    got = task_lifecycle.bulk(b, action, [tn], grace=0)
    assert (got["ok"] == [tn]) is done
    said = got["not_stopped"] if done else got["failed"]
    assert "may still be running" in said[tn]


@pytest.mark.parametrize("how", ["archive", "delete", "purge"])
def test_the_page_is_told(app, start, own_account, monkeypatch, how):
    from neo.web.tests.test_removed_member_stays_out import _sso
    tn = _task(app)
    own_account([start(STUBBORN, _folder(app, tn))], sudo=BROKEN)
    monkeypatch.setattr(threading, "Thread", _Thread)     # signing in uses one
    monkeypatch.setitem(task_lifecycle.stop_task_work.__kwdefaults__, "grace", 0)
    c, _ = _sso(app, PAT)
    r = c.delete(f"/api/tasks/{tn}") if how == "delete" else c.post(f"/api/tasks/{tn}/{how}")
    if how == "purge":
        assert (r.status_code, r.json()["error"]) == (409, "still_running")
        assert "The thread was not deleted" in r.json()["detail"]
    else:
        assert r.status_code == 200
        assert "may still be running" in r.json()["stopped"]["not_stopped"]


# --- the wrapper's own checks -----------------------------------------------

@pytest.mark.parametrize("args", [
    ["HUP", "/a/b", "4242"], ["TERM", "a/b", "4242"], ["TERM", "/", "4242"],
    ["TERM", "/a", "4242"], ["TERM", "/a/../b", "4242"], ["TERM", "/a/b/", "4242"],
    ["TERM", "", "4242"], ["TERM", "/a/b", "4242", "1"], ["TERM", "/a/b", "-1"],
    ["TERM", "/a/b", "0"], ["TERM", "/a/b", "4242; id"], ["TERM"]])
def test_the_wrapper_refuses_what_is_not_plain(args):
    env = {"PATH": os.environ["PATH"], "BASH_FUNC_kill%%": '() { echo "signalled $*"; }'}
    r = subprocess.run([str(WRAPPER), "--inner-stop-in", *args], env=env,
                       capture_output=True, text=True)
    assert r.returncode == 96 and "signalled" not in r.stdout


def test_the_wrapper_signals_only_what_works_in_the_folder(tmp_path, start):
    a, b = tmp_path / "a", tmp_path / "a*"
    a.mkdir()
    b.mkdir()
    pa, pb = start(STUBBORN, a), start(STUBBORN, b)
    env = {"PATH": os.environ["PATH"], "BASH_FUNC_kill%%": '() { echo "signalled $*"; }'}

    def ask(sig, d):
        r = subprocess.run([str(WRAPPER), "--inner-stop-in", sig, str(d),
                            str(pa.pid), str(pb.pid)], env=env, capture_output=True, text=True)
        return r.returncode, r.stdout.split("\n")[:-1]
    assert ask("KILL", b) == (94, [f"signalled -s KILL {pb.pid}"])   # a star is only a name
    assert ask("CHECK", a) == (94, [])
    assert ask("TERM", tmp_path / "none") == (0, [])


def test_the_wrapper_is_quick_with_very_many(tmp_path, start):
    """Somebody could start thousands to run it into its time limit."""
    d = tmp_path / "a"
    d.mkdir()
    p = start(HEADLESS, d)
    many = [str(n) for n in range(4_000_000, 4_004_000)]
    t = time.monotonic()
    r = subprocess.run([str(WRAPPER), "--inner-stop-in", "CHECK", str(d), *many, str(p.pid)])
    assert r.returncode == 94 and time.monotonic() - t < 4


# --- second outside look ------------------------------------------------------

def test_an_account_that_once_worked_here_is_asked_whoever_has_it_now(app, start, own_account):
    """Its person was unshared, or goes by another address now. What they left
    running is still in this folder, and it was reported as stopped."""
    b, tn = _base(app), _task(app, owner=ANN)
    p = start(STUBBORN, _folder(app, tn))
    own_account([p])
    b.log_turn_audit("turn_user_assigned", task_number=tn, requester=PAT, detail="neo-turn-99")
    got = task_lifecycle.stop_task_work(b, b.get_task(tn), grace=0.2)
    assert p.wait(timeout=5) == -signal.SIGKILL and "not_stopped" not in got


def test_only_the_accounts_of_this_thread_count(app):
    b, tn, other = _base(app), _task(app), _task(app, n=2)
    b.log_turn_audit("turn_user_assigned", task_number=tn, requester=PAT, detail="neo-turn-1")
    b.log_turn_audit("turn_user_assigned", task_number=tn, requester=PAT, detail="neo-turn-1")
    b.log_turn_audit("turn_user_assigned", task_number=other, requester=PAT, detail="neo-turn-2")
    b.log_turn_audit("turn_user_refused", task_number=tn, requester=PAT, detail="neo-turn-3")
    assert b.turn_users_of_task(tn) == ["neo-turn-1"]


@pytest.mark.parametrize("find", [
    "exit 1\n",                                             # could not start
    'for a in "$@"; do case "$a" in */task/*) exit 1 ;; esac; done; exec /usr/bin/find "$@"\n',
], ids=["first look", "second look"])
def test_a_look_that_failed_is_not_nothing_there(tmp_path, start, find):
    d, b = tmp_path / "a", tmp_path / "bin"
    d.mkdir()
    b.mkdir()
    (b / "find").write_text("#!/bin/bash\n" + find)
    (b / "find").chmod(0o755)
    p = start(HEADLESS, d)
    r = subprocess.run([str(WRAPPER), "--inner-stop-in", "CHECK", str(d), str(p.pid)],
                       env={"PATH": f"{b}:{os.environ['PATH']}"})
    assert r.returncode == 93


def test_ended_processes_leave_no_doubt(tmp_path, start):
    p = start("print('up', flush=True)", tmp_path)
    end = time.monotonic() + 5
    while "State:\tZ" not in Path(f"/proc/{p.pid}/status").read_text():
        assert time.monotonic() < end
        time.sleep(0.05)
    r = subprocess.run([str(WRAPPER), "--inner-stop-in", "CHECK", str(tmp_path / "x"),
                        str(p.pid), "4000001"])
    assert r.returncode == 0


def test_what_was_started_while_stopping_may_tidy_up_too(app, start):
    """A browser closes its tabs when asked, not when killed."""
    b, tn = _base(app), _task(app)
    ws = _folder(app, tn)
    child = ("import signal, sys, time\n"
             "def bye(*a):\n"
             "    open('tidied', 'w').close(); sys.exit()\n"
             "signal.signal(signal.SIGTERM, bye)\n"
             "open('ready', 'w').close()\n"
             "time.sleep(60)\n")
    p = start("import os, signal, subprocess, sys, time\n"
              "def go(*a):\n"
              f"    subprocess.Popen([sys.executable, '-c', {child!r}],"
              " start_new_session=True, stdout=subprocess.DEVNULL)\n"
              "    while not os.path.exists('ready'): time.sleep(0.02)\n"
              "    sys.exit()\n"
              "signal.signal(signal.SIGTERM, go)\n"
              "print('up', flush=True)\n"
              "time.sleep(60)\n", ws)
    got = task_lifecycle.stop_task_work(b, b.get_task(tn), grace=5)
    assert p.wait(timeout=5) == 0 and "not_stopped" not in got
    assert (ws / "tidied").exists()


def test_threads_that_cannot_be_purged_do_not_hold_up_the_rest(app, monkeypatch):
    b = _base(app)
    stuck, fine = _task(app, n=1), _task(app, n=2)
    for tn, at in ((stuck, 1), (fine, 2)):
        b.soft_delete_task(tn)
        with b._conn() as c:
            c.execute("UPDATE tasks SET deleted_at = ? WHERE task_number = ?", (at, tn))
    real = task_lifecycle.purge_task

    def purge(store, task, **k):
        if task["task_number"] == stuck:
            raise task_lifecycle.StillRunning("it runs")
        return real(store, task, grace=0)
    monkeypatch.setattr(task_lifecycle, "purge_task", purge)
    assert task_lifecycle.purge_expired(b, limit=1) == []
    assert task_lifecycle.purge_expired(b, limit=1) == [fine]
    monkeypatch.setattr(task_lifecycle, "purge_task", real)
    monkeypatch.setitem(real.__kwdefaults__, "grace", 0)
    assert task_lifecycle.purge_expired(b, limit=1) == [stuck]     # tried again


# --- work that left the thread's folder -------------------------------------

def _ran(b, tn, name="neo-turn-99"):
    b.log_turn_audit("turn_user_assigned", task_number=tn, requester=PAT, detail=name)


@pytest.fixture()
def quick(monkeypatch):
    from neo.core import turn_user as tu
    monkeypatch.setattr(tu, "YOUNG_SECS", 0.3, raising=False)


ESCAPES = {
    "another folder": "/", "nothing left to know it by": "/", "a folder that is gone": None}


@pytest.mark.parametrize("how", ESCAPES)
def test_work_that_left_the_folder_stops_with_the_thread(
        app, start, own_account, tmp_path, quick, how):
    b, tn, tn2 = _base(app), _task(app), _task(app, n=2)
    _folder(app, tn)
    ws2 = _folder(app, tn2)
    gone = tmp_path / "gone"
    gone.mkdir()
    code = STUBBORN if "nothing" not in how else (
        "import os; os.setsid(); os.environ.clear()\n" + STUBBORN)
    away = start(code, ESCAPES[how] or gone)
    gone.rmdir()
    # The other thread's own work, one part of it in no thread's folder.
    child = ("import subprocess, sys, time\n"
             "p = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)'],"
             " cwd='/', stdout=subprocess.DEVNULL)\n"
             "print(p.pid, flush=True); time.sleep(60)\n")
    other = subprocess.Popen([sys.executable, "-c", child], cwd=ws2, stdout=subprocess.PIPE)
    try:
        below = int(other.stdout.readline())

        class Below:
            pid = below
            poll = staticmethod(lambda: None)
        own_account([away, other, Below])
        _ran(b, tn)
        got = task_lifecycle.stop_task_work(b, b.get_task(tn), grace=0.2)
        assert away.wait(timeout=5) == -signal.SIGKILL
        assert "not_stopped" not in got
        assert other.poll() is None and Path(f"/proc/{below}/cwd").exists()
        # With the other thread its work goes too, wherever it is.
        _ran(b, tn2)
        task_lifecycle.stop_task_work(b, b.get_task(tn2), grace=0.2)
        assert other.wait(timeout=5) < 0
    finally:
        other.kill()
        other.wait()
        other.stdout.close()
        try:
            os.kill(below, signal.SIGKILL)
        except ProcessLookupError:
            pass


def test_work_hidden_in_an_archived_thread_stops_too(app, start, own_account, quick):
    b, tn, old = _base(app), _task(app), _task(app, n=2)
    p = start(STUBBORN, _folder(app, old))
    b.archive_task(old)
    own_account([p])
    _ran(b, tn)
    task_lifecycle.stop_task_work(b, b.get_task(tn), grace=0)
    assert p.wait(timeout=5) == -signal.SIGKILL


def test_a_job_that_is_just_starting_gets_to_its_folder(
        app, start, own_account, monkeypatch):
    from neo.core import turn_user as tu
    monkeypatch.setattr(tu, "YOUNG_SECS", 3.0, raising=False)
    b, tn, tn2 = _base(app), _task(app), _task(app, n=2)
    go = ("import os, sys, time; print('up', flush=True); time.sleep(1)\n"
          "os.chdir(sys.argv[1]); time.sleep(60)\n")
    p = start(go, "/", args=(str(_folder(app, tn2)),))
    own_account([p])
    _ran(b, tn)
    task_lifecycle.stop_task_work(b, b.get_task(tn), grace=0)
    assert p.poll() is None


def test_an_account_that_never_worked_here_keeps_its_other_work(app, start, own_account, quick):
    """Pat may read this thread; what Pat runs elsewhere is no part of it."""
    b, anns = _base(app), _task(app, owner=ANN)
    b.append_vulcan_message(task_number=anns, author=PAT, source="web", body="hi", now=1)
    p = start(STUBBORN, "/")
    own_account([p])
    task_lifecycle.stop_task_work(b, b.get_task(anns), grace=0)
    assert p.poll() is None


def test_the_timetable_keeps_only_the_jobs_of_open_threads(
        app, own_account, tmp_path, quick):
    from tools import detach
    b, tn, tn2 = _base(app), _task(app), _task(app, n=2)
    mine, theirs = (
        detach._cron_line(_folder(app, n) / ".home" / detach.JOBS_DIRNAME / "spool")
        for n in (tn, tn2))
    forged = "* * * * * /bin/evil " + theirs[theirs.index(detach.CRON_TAG):]
    own = "*/5 * * * * cd / && ./again"
    tab = tmp_path / "tab"
    tab.write_text("\n".join(["# a note", mine, own, theirs, forged, ""]))
    own_account([])
    _ran(b, tn)
    assert "not_stopped" not in task_lifecycle.stop_task_work(b, b.get_task(tn), grace=0)
    on = [x for x in tab.read_text().splitlines() if x and not x.startswith("#")]
    assert on == [theirs]
    assert f"#removed# {own}" in tab.read_text()
    # A forged line alone is put right, not run.
    tab.write_text(forged + "\n")
    task_lifecycle.stop_task_work(b, b.get_task(tn), grace=0)
    assert tab.read_text() == theirs + "\n"


def test_work_outside_that_will_not_stop_is_said(app, start, own_account, quick):
    b, tn = _base(app), _task(app)
    p = start(STUBBORN, "/")
    own_account([p], sudo=(
        'case "$*" in *inner-stop\\ *) exit 0;; esac\n'
        'while [ "$1" != -- ]; do shift; done; shift\nPATH="$(dirname "$0")/../inner:$PATH" exec "$@"\n'))
    _ran(b, tn)
    assert "not_stopped" in task_lifecycle.stop_task_work(b, b.get_task(tn), grace=0)
    assert p.poll() is None


# --- work that makes itself hard to see ---------------------------------------

def test_work_that_nobody_may_look_into_stops_too(app, start, own_account, quick):
    b, tn = _base(app), _task(app)
    p = start("import ctypes; ctypes.CDLL(None).prctl(4, 0, 0, 0, 0)\n" + STUBBORN, "/")
    own_account([p])
    _ran(b, tn)
    got = task_lifecycle.stop_task_work(b, b.get_task(tn), grace=0)
    assert p.wait(timeout=5) == -signal.SIGKILL and "not_stopped" not in got


def test_hidden_work_of_somebody_who_had_no_turn_here_is_said(app, start, own_account, quick):
    b, tn = _base(app), _task(app)
    p = start("import ctypes; ctypes.CDLL(None).prctl(4, 0, 0, 0, 0)\n" + STUBBORN, "/")
    own_account([p])
    assert "not_stopped" in task_lifecycle.stop_task_work(b, b.get_task(tn), grace=0)
    assert p.poll() is None


CHAIN = ("import os, sys, time\n"
         "end = time.time() + 40\n"
         "print('up', flush=True)\n"
         "while time.time() < end and not os.path.exists(sys.argv[1]):\n"
         "    if os.fork(): os._exit(0)\n"
         "    time.sleep(0.004)\n")


@pytest.mark.parametrize("all_of_it", ["archive", "person removed"])
def test_work_that_hands_itself_on_all_the_time_stops_too(
        app, start, own_account, monkeypatch, tmp_path, quick, all_of_it):
    """Each process starts the next one and ends: whoever is named is gone."""
    from neo.core import turn_user as tu
    b, tn, stop = _base(app), _task(app), tmp_path / "stop"

    def there(_name="neo-turn-99"):
        out = []
        for d in os.listdir("/proc"):
            try:
                if d.isdigit() and str(stop).encode() in Path(f"/proc/{d}/cmdline").read_bytes():
                    out.append(int(d))
            except OSError:
                pass
        return out
    start(CHAIN, "/", args=(str(stop),))
    # The stand-in for "all of this account in one step" is a file they look for.
    own_account([], sudo=(
        f'case "$*" in *--inner-stop-all*) touch "{stop}"; sleep 0.3; exit 0;; '
        f'*--inner-any*) [ -e "{stop}" ] && exit 0; exit 94;; esac\n'
        'while [ "$1" != -- ]; do shift; done; shift\n'
        'PATH="$(dirname "$0")/../inner:$PATH" exec "$@"\n'))
    monkeypatch.setattr(tu, "account_pids", there)
    _ran(b, tn)
    try:
        if all_of_it == "archive":
            got = task_lifecycle.stop_task_work(b, b.get_task(tn), grace=0)
            assert "not_stopped" not in got
        else:
            tu.stop_account("neo-turn-99", grace=0)
        assert stop.exists() and not there()
    finally:
        stop.touch()


def test_only_the_named_account_itself_can_be_stopped_as_a_whole(tmp_path):
    """The shell's kill is replaced, so this can never do it for real."""
    (tmp_path / "id").write_text("#!/bin/sh\necho neo-turn-99\n")
    (tmp_path / "id").chmod(0o755)
    me = subprocess.run(["id", "-un"], capture_output=True, text=True).stdout.strip()
    for name in ("neo-turn-99", "", "root", "no-such"):
        if name == me:
            continue
        for what in ("--inner-stop-all", "--inner-any"):
            r = subprocess.run(
                ["bash", "-c", 'kill() { echo "KILL $*"; return 1; }; export -f kill; '
                               'exec bash "$0" "$@"', str(WRAPPER), what, name],
                env={"PATH": f"{tmp_path}:{os.environ['PATH']}"}, capture_output=True, text=True)
            assert r.returncode == 95 and "KILL" not in r.stdout


def test_a_folder_that_only_has_the_name_of_an_open_one_is_no_excuse(
        app, start, own_account, tmp_path, quick):
    b, tn, tn2 = _base(app), _task(app), _task(app, n=2)
    ws2 = _folder(app, tn2)
    away = tmp_path / "away"
    away.mkdir()
    fake = ["unshare", "-Urm", "--", "sh", "-c",
            'mount --bind "$1" "$2" && cd "$2" && exec "$3" -c "$4"', "x",
            str(away), str(ws2), sys.executable, STUBBORN]
    p = subprocess.Popen(fake, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
    try:
        if not p.stdout.readline():
            pytest.skip("this system gives nobody a file system view of their own")
        own_account([p])
        _ran(b, tn)
        task_lifecycle.stop_task_work(b, b.get_task(tn), grace=0)
        assert p.wait(timeout=5) == -signal.SIGKILL
    finally:
        p.kill()
        p.wait()
        p.stdout.close()


# --- what must go on ------------------------------------------------------------

def test_a_thread_that_opens_meanwhile_keeps_its_work(
        app, start, own_account, monkeypatch, tmp_path, quick):
    from neo.core import turn_user as tu
    from tools import detach
    b, tn = _base(app), _task(app)
    own_account([])
    _ran(b, tn)
    ps, tab = [], tmp_path / "tab"
    monkeypatch.setattr(tu, "stop_in_folder",
                        lambda *a, **k: None)

    def listed(name):
        if not ps:
            ws = _folder(app, _task(app, n=2))
            ps.append(start(STUBBORN, ws))
            ps.append(detach.pool_cron_line(ws))
            tab.write_text(ps[1] + "\n")
        return [ps[0].pid] if ps[0].poll() is None else []
    monkeypatch.setattr(tu, "account_pids", listed)
    assert "not_stopped" not in task_lifecycle.stop_task_work(b, b.get_task(tn), grace=0)
    assert ps[0].poll() is None and tab.read_text() == ps[1] + "\n"


def test_a_line_switched_off_too_early_is_switched_on_again(app, own_account, tmp_path):
    from neo.core import turn_user as tu
    from tools import detach
    line, tab = detach.pool_cron_line("/x/thread-2"), tmp_path / "tab"
    own_account([])
    tab.write_text(line + "\n")
    for on in ([], [line]):
        tu._as_account("neo-turn-99", "--cron-keep", detach.CRON_TAG, feed="\n".join(on) + "\n")
        assert tab.read_text() == ("" if on else "#removed# ") + line + "\n"


def _handed_on(b, old, new):
    from neo.web import phoenix
    phoenix.ensure_schema(b)
    with b._conn() as c:
        c.execute("INSERT INTO phoenix_lineage (parent_task, child_task, generation, mode, "
                  "created_at) VALUES (?,?,1,'manual',1)", (old, new))
    b.archive_task(old)


def test_jobs_another_thread_took_over_go_on_until_that_one_ends(
        app, start, own_account, quick):
    b, tn, old, new = _base(app), _task(app), _task(app, n=2), _task(app, n=3)
    p = start(STUBBORN, _folder(app, old))
    _handed_on(b, old, new)
    own_account([p])
    for n in (tn, new):
        _ran(b, n)
    task_lifecycle.stop_task_work(b, b.get_task(tn), grace=0)
    assert p.poll() is None
    task_lifecycle.stop_task_work(b, b.get_task(new), grace=0)
    assert p.wait(timeout=5) == -signal.SIGKILL


@pytest.mark.parametrize("runs", [True, False], ids=["a turn", "left behind"])
def test_a_turn_without_a_thread_goes_on_and_nothing_it_left(
        app, start, own_account, monkeypatch, quick, runs):
    """Mail, Teams and triage have folders of their own beside the threads'."""
    from neo.core import turn_user as tu
    b, tn = _base(app), _task(app)
    ws = _folder(app, tn).parent / "triage-users" / "pat"
    ws.mkdir(parents=True)
    p = start(STUBBORN, ws)
    own_account([p])
    _ran(b, tn)
    if not runs:
        monkeypatch.setattr(tu, "_uid", lambda pid: 0)
    task_lifecycle.stop_task_work(b, b.get_task(tn), grace=0)
    assert (p.poll() is None) is runs


def test_two_stops_of_one_person_do_not_take_each_other_for_work(
        own_account, quick, monkeypatch, tmp_path):
    """The wrapper of a stop runs as the account and in no thread's folder."""
    from neo.core import turn_user as tu
    busy, most = [], []

    def wrapper(name, *args, out=None, **k):
        busy.append(1)
        most.append(len(busy))
        time.sleep(0.02)
        busy.pop()
        if out is not None:
            out.append("")
        return 0
    monkeypatch.setattr(tu, "_as_account", wrapper)
    monkeypatch.setattr(tu, "account_pids", lambda name: [4242])
    monkeypatch.setattr(tu, "_outside", lambda name, now_open: ({}, bool(wrapper(name))))
    nothing = tu.Open([], "/nowhere", "#x", [])
    import _thread                  # the fixture has no real threading.Thread
    left, wrong = [1, 1, 1], []

    def go(what, *args):
        try:
            what("neo-turn-99", *args)
        except Exception as e:  # noqa: BLE001
            wrong.append(e)
        left.pop()
    for what, arg in ((tu.stop_outside, lambda: nothing), (tu.stop_outside, lambda: nothing),
                      (tu.stop_in_folder, tmp_path)):
        _thread.start_new_thread(go, (what, arg))
    end = time.monotonic() + 60
    while left and time.monotonic() < end:
        time.sleep(0.05)
    assert not left and not wrong and len(most) > 20 and max(most) == 1


@pytest.mark.parametrize("held", ["once", "always"])
def test_work_that_ends_the_wrapper_is_stopped_all_the_same(
        app, own_account, quick, monkeypatch, held):
    from neo.core import turn_user as tu
    from neo.core.turn_user import TurnUserUnavailable
    b, tn = _base(app), _task(app)
    _folder(app, tn)
    own_account([])
    alive, asked = [4242], []

    def wrapper(name, *args, out=None, **k):
        asked.append(args[0])
        if args[0] == "--stop-all" and (held == "once" or asked.count("--stop-all") > 1):
            alive.clear()
            return 0
        if args[0] in ("--stop", "--stop-all") and alive:
            raise TurnUserUnavailable("killed")
        if out is not None:
            out.append("4242\0/\0" if alive else "")
        return 0
    monkeypatch.setattr(tu, "_as_account", wrapper)
    monkeypatch.setattr(tu, "account_pids", lambda name: list(alive))
    monkeypatch.setattr(tu, "_parent_and_age", lambda pid: (1, 99.0))
    monkeypatch.setattr(tu, "_anything", lambda name: bool(alive))
    _ran(b, tn)
    got = task_lifecycle.stop_task_work(b, b.get_task(tn), grace=0)
    assert not alive and "not_stopped" not in got


def test_a_busy_build_is_not_taken_for_work_that_got_away(own_account, quick, monkeypatch):
    """Its short steps end before anybody can look at them."""
    from neo.core import turn_user as tu
    looks, asked = [], []

    def outside(name, now_open):
        looks.append(1)
        return {}, len(looks) < 40
    monkeypatch.setattr(tu, "_outside", outside)
    monkeypatch.setattr(tu, "account_pids", lambda name: [])
    monkeypatch.setattr(tu, "YOUNG_SECS", 0.5)
    monkeypatch.setattr(tu, "_as_account", lambda name, *a, **k: asked.append(a[0]) or 0)
    tu.stop_outside("neo-turn-99", lambda: tu.Open([], "/nowhere", "#x", []), grace=0)
    assert "--stop-all" not in asked
