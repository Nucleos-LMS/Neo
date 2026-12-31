"""The root half of stopping a turn account's work. No test here is root or reaches an
account: where the real one signals a whole account, these signal one process group
of the test's own."""
import hashlib
import importlib.util
import json
import os
import signal
import subprocess
import sys
import textwrap
import time
from pathlib import Path

import pytest

from neo.core import turn_user as tu

ROOT = Path(__file__).resolve().parents[3]
HELPER = ROOT / "tools" / "turn_stop_root.py"
ME = os.getuid()


@pytest.fixture
def T(monkeypatch):
    spec = importlib.util.spec_from_file_location("turn_stop_root", HELPER)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    monkeypatch.setattr(mod.os, "kill", lambda *a: pytest.fail("kill() in a test"))
    return mod


@pytest.fixture
def start():
    ps = []

    def go(code, cwd="/", **kw):
        p = subprocess.Popen([sys.executable, "-c", code], cwd=cwd, start_new_session=True, **kw)
        ps.append(p)
        return p
    yield go
    for p in ps:
        for sig in (signal.SIGKILL, signal.SIGCONT):
            try:
                os.killpg(p.pid, sig)
            except OSError:
                pass
        p.wait(5)


SLEEP = "import time; time.sleep(60)"


def test_only_root_and_only_a_turn_account(T, monkeypatch):
    r = subprocess.run([sys.executable, "-I", str(HELPER), "neo-turns", "neo-turn-99", "any"],
                       capture_output=True, text=True)
    assert r.returncode == 95 and "sudo" in r.stderr
    from collections import namedtuple
    P, G = namedtuple("P", "pw_name pw_uid pw_gid"), namedtuple("G", "gr_gid")
    rows = [P("root", 0, 0), P("neo", 70001, 70001), P("neo-turn-01", 70002, 70009),
            P("neo-turn-02", 70003, 70009), P("twin", 70003, 70001), P("zero", 0, 70009),
            P("me", ME, 70009)]
    monkeypatch.setattr(T.pwd, "getpwall", lambda: rows)
    monkeypatch.setattr(T.pwd, "getpwnam", lambda n: {r.pw_name: r for r in rows}[n])
    monkeypatch.setattr(T.grp, "getgrnam", lambda n: {"neo-turns": G(70009), "root": G(0)}[n])
    assert T.account("neo-turns", "neo-turn-01").pw_uid == 70002
    for g, n in (("neo-turns", "neo"), ("neo-turns", "root"), ("neo-turns", "neo-turn-02"),
                 ("neo-turns", "zero"), ("neo-turns", "me"), ("root", "root"),
                 ("neo-turns", "nobody-here"), ("other", "neo-turn-01")):
        with pytest.raises(SystemExit) as e:
            T.account(g, n)
        assert e.value.code == 95, (g, n)


def test_the_whole_account_is_only_reached_by_one_that_may_reach_nothing_else(T):
    """This test is not root: nothing is forked and nothing signalled."""
    with pytest.raises(SystemExit) as e:
        T.send_all(ME, signal.SIGKILL)
    assert e.value.code == 95


@pytest.mark.parametrize("become", ["nothing", "caps"])
def test_a_sender_that_did_not_become_the_account_sends_nothing(T, monkeypatch, tmp_path, become):
    mark = tmp_path / "sent"
    monkeypatch.setattr(T.os, "kill", lambda *a: mark.write_text("x"))
    monkeypatch.setattr(T.os, "getuid", lambda: 0)
    for f in ("setgroups", "setresgid", "setresuid"):
        monkeypatch.setattr(T.os, f, lambda *a: None)
    if become == "caps":
        monkeypatch.setattr(T.os, "getresuid", lambda: (T.NOBODYS, 70002, T.NOBODYS))
        monkeypatch.setattr(T, "status", lambda pid: {"CapEff": "20", "CapPrm": "20"})
    with pytest.raises(SystemExit) as e:
        T.send_all(70002, signal.SIGKILL)
    assert e.value.code == 95 and not mark.exists()


def test_a_signal_goes_only_to_the_accounts_own(T, start):
    p = start(SLEEP)
    T.send(p.pid, signal.SIGKILL, ME + 1)
    time.sleep(0.1)
    assert p.poll() is None
    T.send(p.pid, signal.SIGKILL, ME)
    assert p.wait(5) == -9


@pytest.mark.parametrize("args", [
    ["stop"], ["stop", "HUP", "42"], ["stop", "KILL", "1"], ["stop", "KILL", "-1"], ["stop", "KILL", "0"],
    ["stop", "KILL", "4 2"], ["stop-in", "KILL", "/a", "42"], ["stop-in", "KILL", "/a/../b/c", "42"],
    ["stop-in", "KILL", "/a/b/", "42"], ["stop-in", "KILL", "a/b/c", "42"], ["stop-in", "HUP", "/a/b", "42"],
    ["cron-keep"], ["cron-keep", ""], ["else"], []])
def test_what_is_not_plain_is_refused(T, monkeypatch, args):
    monkeypatch.setattr(T, "account", lambda g, n: T.pwd.getpwuid(ME))
    monkeypatch.setattr(T, "send", lambda *a: pytest.fail("signalled"))
    with pytest.raises(SystemExit) as e:
        T.main(["neo-turns", "neo-turn-99", *args])
    assert e.value.code == 96


def test_a_folder_is_looked_up_and_stopped(T, monkeypatch, start, tmp_path, capsys):
    monkeypatch.setattr(T, "account", lambda g, n: T.pwd.getpwuid(ME))
    a, b = tmp_path / "a", tmp_path / "ab"
    a.mkdir(), b.mkdir()
    # Its first thread has ended: the process shows no folder of its own then.
    headless = ("import ctypes, threading, time\nthreading.Thread(target=time.sleep, args=(60,)).start()\n"
                "print('up', flush=True)\nctypes.CDLL(None).pthread_exit(None)")
    p, q = start(SLEEP, a), start(SLEEP, b)
    h = start(headless, a, stdout=subprocess.PIPE)
    h.stdout.readline()
    time.sleep(0.3)
    pids = [str(x.pid) for x in (p, q, h)]
    T.main(["g", "n", "where", *pids])
    out = capsys.readouterr().out.split("\0")
    assert dict(zip(out[::2], out[1::2])) == {pids[0]: str(a), pids[1]: str(b), pids[2]: str(a)}
    assert T.main(["g", "n", "stop-in", "CHECK", str(a), *pids]) == 94
    assert T.main(["g", "n", "stop-in", "KILL", str(a), *pids]) == 94
    assert p.wait(5) == h.wait(5) == -9 and q.poll() is None
    assert T.main(["g", "n", "stop-in", "CHECK", str(a), *pids]) == 0


def test_the_timetable_keeps_only_the_named_lines(T):
    mark = "# neo-job "
    k1, k2 = "* * * * * run a # neo-job a", "* * * * * run b # neo-job b"
    tab = f"# a note\n\n{k1.replace('run', 'evil')}\n* * * * * evil\n#removed# {k2}\n{k1}\n"
    assert T.kept(tab, mark, [k1, k2]) == (
        f"# a note\n\n{k1}\n#removed# * * * * * evil\n{k2}\n#removed# {k1}\n")
    assert T.kept(tab, "", []) == (
        f"# a note\n\n#removed# {k1.replace('run', 'evil')}\n#removed# * * * * * evil\n"
        f"#removed# {k2}\n#removed# {k1}\n")


# --- both halves together, on one process group ------------------------------

CHAIN = """
import os, signal, sys
signal.signal(signal.SIGTERM, signal.SIG_IGN)
while True:              # the next one goes on, this one ends: nobody can name it in time
    if os.fork():
        os._exit(0)
"""


@pytest.fixture
def held(T, monkeypatch, tmp_path):
    """turn_user calls the real helper, for the process groups in GROUPS."""
    groups = tmp_path / "groups"
    groups.write_text("[]")
    stub = tmp_path / "helper.py"
    stub.write_text(textwrap.dedent(f"""
        import importlib.util, json, os, pwd, sys
        s = importlib.util.spec_from_file_location("h", {str(HELPER)!r})
        h = importlib.util.module_from_spec(s); s.loader.exec_module(h)
        G = json.load(open({str(groups)!r}))
        def pgid(p):
            try: return os.getpgid(p)
            except OSError: return 0
        real = h.theirs
        h.theirs = lambda p, uid: pgid(p) in G and real(p, uid)
        h.account = lambda g, n: pwd.getpwuid(os.getuid())
        def send_all(uid, sig):
            there = False
            for g in G:
                try: os.killpg(g, sig); there = True
                except OSError: pass
            return there
        h.send_all = send_all
        h.cron = lambda *a: None
        sys.exit(h.main(sys.argv[1:]))
        """))
    calls = []

    def command(name, args):
        calls.append(args[0])
        return [sys.executable, str(stub), "g", name, args[0].removeprefix("--"), *args[1:]]
    monkeypatch.setattr(tu, "ROOT_STOP", stub)
    monkeypatch.setattr(tu, "_stop_command", command)
    monkeypatch.setattr(tu, "YOUNG_SECS", 0.5)
    monkeypatch.setattr(tu, "account_pids", lambda name: _look(json.loads(groups.read_text()))[0])
    monkeypatch.setattr(tu, "_just_ended", lambda name: _look(json.loads(groups.read_text()))[1])
    monkeypatch.setattr(tu.paths if hasattr(tu, "paths") else __import__("neo.core.paths", fromlist=["x"]),
                        "web_data_dir", lambda: tmp_path / "w")
    return groups, calls


def _look(groups):
    """account_pids and _just_ended, for process groups."""
    out, ended = [], set()
    for d in map(int, filter(str.isdigit, os.listdir("/proc"))):
        try:
            with open(f"/proc/{d}/stat") as fh:
                f = fh.read().rsplit(")", 1)[1].split()
        except OSError:
            f = None
        if f and int(f[2]) in groups and f[0] not in "ZX":
            out.append(d)
        elif f is None or int(f[2]) in groups:
            ended.add(d if f else -d)
    return sorted(out), ended


def _pgid(pid):
    try:
        return os.getpgid(pid)
    except OSError:
        return 0


def test_work_that_hands_itself_on_ends_and_the_other_threads_stay(held, start, tmp_path):
    groups, calls = held
    other = tmp_path / "thread-2"
    other.mkdir()
    keep = start("import os, signal, time\n"
                 "signal.signal(signal.SIGCONT, lambda *a: os.write(1, b'on\\n'))\n"
                 "while True: time.sleep(0.05)", other, stdout=subprocess.PIPE)
    chain = start(CHAIN)
    groups.write_text(json.dumps([keep.pid, chain.pid]))
    now = tu.Open([str(other)], "/nowhere", "#x", [])
    tu.stop_outside("neo-turn-99", lambda: now, grace=0)
    assert "--hold" in calls and "--stop-all" not in calls
    with pytest.raises(ProcessLookupError):
        for _ in range(100):
            os.killpg(chain.pid, 0)
            chain.poll()
            time.sleep(0.02)
    assert keep.poll() is None and keep.stdout.readline() == b"on\n"     # held, and let go
    with open(f"/proc/{keep.pid}/stat") as fh:
        assert fh.read().rsplit(")", 1)[1].split()[0] in "SR"


def test_a_failed_stop_leaves_the_other_threads_alone(held, start, tmp_path, monkeypatch):
    groups, calls = held
    other = tmp_path / "thread-2"
    other.mkdir()
    keep, lost = start(SLEEP, other), start(SLEEP)
    groups.write_text(json.dumps([keep.pid, lost.pid]))
    real = tu._stop_command
    monkeypatch.setattr(tu, "_stop_command", lambda n, a: ["false"] if a[0] == "--stop" else real(n, a))
    with pytest.raises(tu.TurnUserUnavailable):
        tu.stop_outside("neo-turn-99", lambda: tu.Open([str(other)], "/nowhere", "#x", []), grace=0)
    assert keep.poll() is None and "--stop-all" not in calls


def test_what_was_held_goes_on_when_the_caller_is_gone(held, start):
    groups, _ = held
    p = start(SLEEP)
    groups.write_text(json.dumps([p.pid]))
    h = subprocess.Popen(tu._stop_command("neo-turn-99", ("--hold",)),
                         stdin=subprocess.PIPE, stdout=subprocess.PIPE, start_new_session=True)
    assert h.stdout.readline() == b"held\n"

    def state():
        with open(f"/proc/{p.pid}/stat") as fh:
            return fh.read().rsplit(")", 1)[1].split()[0]
    assert state() == "T"
    os.killpg(h.pid, signal.SIGTERM)        # kill() is closed to these tests
    h.wait(10)
    assert state() in "SR"


def test_a_process_name_does_not_say_whose_it_is(T, start):
    """Its name comes first in what the kernel says about it, and is its own choice."""
    p = start("import time; open('/proc/self/comm', 'w').write('a\\rUid:\\t0'); print(1, flush=True); "
              "time.sleep(60)", stdout=subprocess.PIPE)
    p.stdout.readline()
    with open(f"/proc/{p.pid}/comm", newline="\n") as fh:
        assert fh.read() == "a\rUid:\t0\n"
    assert tu._uid(p.pid) == ME and T.theirs(p.pid, ME) and not T.theirs(p.pid, 0)


def test_a_hold_that_ran_out_proves_nothing(held, start, monkeypatch):
    groups, _ = held
    p = start(SLEEP)
    groups.write_text(json.dumps([p.pid]))
    with tu._held("neo-turn-99") as still:
        assert still()
        helper = subprocess.run(["pgrep", "-P", str(ME and os.getpid()), "-f", "helper.py"],
                                capture_output=True, text=True).stdout.split()
        fd = os.pidfd_open(int(helper[0]))      # kill() is closed to these tests
        signal.pidfd_send_signal(fd, signal.SIGTERM)
        os.close(fd)
        for _ in range(200):
            if not still():
                break
            time.sleep(0.05)
        assert not still()


def test_just_ended_work_is_seen(start):
    import pwd
    name = pwd.getpwuid(ME).pw_name
    p = start("pass")
    for _ in range(200):
        if p.pid in tu._just_ended(name):       # nobody has waited for it yet
            break
        time.sleep(0.05)
    else:
        pytest.fail("not seen")
    p.wait(5)
    assert p.pid not in tu._just_ended(name)


# --- installing it -----------------------------------------------------------

def test_the_helper_comes_with_the_accounts_and_only_a_release_changes_it():
    from neo.install import neo_update as U
    from tools import neo_localmods as M
    sh = (ROOT / "tools/turn_users_provision.sh").read_text()
    assert 'NOPASSWD: %s %s *' in sh and "-m 0755 -o root -g root" in sh
    assert str(tu.ROOT_STOP) in sh and str(U.TURN_STOP) == str(tu.ROOT_STOP)
    assert U.protected_paths(["tools/turn_stop_root.py"])
    assert "tools/turn_stop_root.py".startswith(M.RELEASE_ONLY)


@pytest.mark.parametrize("case,changes", [
    ("signed", True), ("local", False), ("unsigned", False), ("older", False), ("absent", False)])
def test_an_update_refreshes_it_from_a_signed_release_only(tmp_path, monkeypatch, case, changes):
    from neo.install import neo_update as U
    rel, dest = tmp_path / "r", tmp_path / "neo-turn-stop"
    (rel / "tools").mkdir(parents=True)
    new = b"VERSION = 2\n"
    (rel / "tools/turn_stop_root.py").write_bytes(new)
    if case != "absent":
        dest.write_bytes(b"VERSION = 3\n" if case == "older" else b"VERSION = 1\n")
    m = {"files_sha256": {"tools/turn_stop_root.py":
                          "0" * 64 if case == "unsigned" else hashlib.sha256(new).hexdigest()}}
    monkeypatch.setattr(U, "read_manifest", lambda r: {**m, "local": True} if case == "local" else m)
    assert U.refresh_turn_stop(rel, dest) is changes
    assert (dest.exists() and dest.read_bytes() == new) is changes
