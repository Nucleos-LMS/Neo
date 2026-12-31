"""Root never hands over what it finds: the restore and the move of an old server.

Neo's account owns the data folder, so it can put one of root's own folders under
any name in there. Root therefore writes a copy WITH that account as its acting
one, and changes the owner of nothing."""
from __future__ import annotations

import contextlib
import fcntl
import getpass
import hashlib
import io
import json
import os
import re
import shutil
import signal
import sqlite3
import stat
import subprocess
import sys
import tarfile
from pathlib import Path
from types import SimpleNamespace

import pytest

from neo.web.tests.root_stand_in import root_stand_in

REPO = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(REPO / "neo" / "install"))
import cron_port  # noqa: E402
import legacy_map as LM  # noqa: E402
import neo_restore as R  # noqa: E402

ME = getpass.getuser()      # asked before a test pretends to be root
CUTOVER = REPO / "neo/install/legacy_cutover_root.sh"
KEEP_FREE = getattr(R, "KEEP_FREE", 0)
_seen: list | None = None


def _hook(event, args):     # cannot be taken off again, so it only notes while a test asks
    if _seen is None or event not in ("open", "os.mkdir", "os.symlink", "os.rename", "os.remove",
                                      "os.chmod", "os.chown", "os.utime", "sqlite3.connect"):
        return
    if event == "open" and not (isinstance(args[2], int) and args[2] & (os.O_WRONLY | os.O_RDWR | os.O_CREAT)):
        return
    _seen.append((event, args[1] if event in ("os.symlink", "os.rename") else args[0], os.geteuid()))


sys.addaudithook(_hook)


class Roots:
    """What a look at a file says, only that it is root's."""
    def __init__(self, st):
        self._st, self.st_uid, self.st_gid = st, 0, 0

    def __getattr__(self, n):
        return getattr(self._st, n)


@pytest.fixture()
def move(tmp_path, monkeypatch):
    """An old checkout, a new data folder, and `run`: the restore as pretended root."""
    monkeypatch.setenv("PYTHONDONTWRITEBYTECODE", "1")
    old, home, data, etc = (tmp_path / n for n in ("old", "oldhome", "data", "etc"))
    ws = old / LM.SLACK_DIR / "workspaces/t1"
    (ws / ".claude").mkdir(parents=True)
    (ws / "notes.md").write_text("notes")
    os.utime(ws / "notes.md", (1_600_000_000, 1_600_000_000))
    (ws / "run.sh").write_text("#!/bin/sh\n")
    (ws / "run.sh").chmod(0o755)
    (ws / "CLAUDE.md").write_text(f"work in {old}/{LM.SLACK_DIR}/workspaces/t1\n")
    (ws / "link").symlink_to("notes.md")
    (ws / "refs").mkdir(mode=0o700)
    (ws / "repo").symlink_to(f"{old}/{LM.SLACK_DIR}/workspaces/t1")
    app = home / LM.APPS_DIR / "demo/git/deep"
    app.mkdir(parents=True)
    (app / "x").write_text("x")
    (tmp_path / "oldcreds").mkdir()
    (tmp_path / "oldcreds/vault_master.key").write_text("k")
    data.mkdir()
    etc.mkdir()
    (tmp_path / "opt").mkdir()
    (etc / "neo.env").write_text("A=b\n")
    root = root_stand_in(monkeypatch, tmp_path)
    monkeypatch.setattr(R, "left_running", lambda uid, proc=None: [])
    uid = getattr(R, "_uid", None)      # a record that root wrote, unless a test says it is not
    monkeypatch.setattr(R, "_uid", lambda p: 0 if p == tmp_path / "opt" / R.MARKER and p.exists()
                        or p == data / R.MARKER and run.roots_record else uid(p), raising=False)
    handed = []
    for n in ("chown", "fchown", "lchown"):
        monkeypatch.setattr(os, n, lambda p, *a, **k: handed.append(str(p)))

    def run(*extra, units=lambda: [], migrate=lambda t: []):
        global _seen
        out, _seen = io.StringIO(), []
        try:
            rc = R.main(["--from-legacy", str(old), "--old-home", str(home), "--data", str(data), "--etc", str(etc),
                         "--code", str(tmp_path / "opt/current"), "--source-creds", str(tmp_path / "oldcreds"),
                         "--service-user", ME, "--files-only", *(extra or ["--apply"])],
                        units_active=units, migrate=migrate, out=out)
        finally:
            did, _seen = _seen, None
        return rc, out.getvalue(), did
    run.roots_record, run.lock = True, tmp_path / "opt/update.lock"
    run.old, run.data, run.handed, run.neo, run.tmp = old, data, handed, root.neo[0], tmp_path
    return run


def test_the_restore_makes_every_file_and_folder_as_the_service_user(move):
    rc, out, did = move()
    assert rc == 0, out
    ws, app = move.data / "workspaces/t1", move.data / "apps/demo/git/deep/x"
    assert (ws / "notes.md").read_text() == "notes" and app.read_text() == "x"
    assert int((ws / "notes.md").stat().st_mtime) == 1_600_000_000      # the next run's quick check
    assert (ws / "run.sh").stat().st_mode & 0o777 == 0o755
    assert (ws / "CLAUDE.md").read_text() == f"work in {ws}\n"
    assert os.readlink(ws / "link") == "notes.md" and os.readlink(ws / "repo") == str(ws)
    here = [(e, str(p), who) for e, p, who in did if str(p).startswith(str(move.data))]
    made = {p for e, p, _ in here}
    assert {str(app), str(app.parent), str(app.parent.parent), str(ws / "repo"), str(ws / "CLAUDE.md"),
            str(ws / "refs"), str(move.data / "credentials/vault_master.key")} <= made
    assert (ws / "refs").stat().st_mode & 0o777 == 0o700
    as_root = [(e, p) for e, p, who in here if who != move.neo
               and R.MARKER not in p]
    assert not as_root


def test_the_restore_hands_over_nothing_that_was_put_in_its_way(move):
    planted = move.data / "apps/roots-own/secret"
    planted.parent.mkdir(parents=True)
    planted.write_text("root's")
    real = os.lstat
    os.lstat = lambda p, **k: Roots(real(p, **k)) if "roots-own" in str(p) else real(p, **k)
    try:
        rc, out, _ = move()
    finally:
        os.lstat = real
    assert rc == 0, out
    assert not move.handed
    assert "2 thing(s) in" in out and "roots-own" in out


def test_the_restore_takes_no_file_name_from_a_record_the_service_user_can_write(move):
    outside = move.tmp / "etc/shadow-stand-in"
    outside.write_text("root's")
    for text in (json.dumps({"dbs": {"../etc/shadow-stand-in": "0", "state.db": "1"}}), "[]", '{"dbs": 3}'):
        (move.data / R.MARKER).write_text(text)
        rc, out, _ = move()
        assert rc == 0 and not move.handed, out
        (move.data / "workspaces/t1/notes.md").unlink()     # so the next round has work
    (move.data / R.MARKER).write_text(json.dumps({"dbs": {"../etc/shadow-stand-in": "0", "state.db": "1"}}))
    t = R.Target.resolve(str(move.data), str(move.tmp / "etc"), str(move.tmp / "opt/current"))
    assert R._read_marker(t)["dbs"] == {"state.db": "1"}
    move()
    kept = json.loads((move.data / R.MARKER).read_text())["dbs"]
    assert hashlib.sha256(b"root's").hexdigest() not in kept.values()


def test_a_copy_that_is_someone_elses_is_made_again_not_handed_over(move, monkeypatch):
    assert move()[0] == 0
    assert "NOTHING TO DO" in move()[1]
    f = move.data / "workspaces/t1/notes.md"
    before = f.stat().st_ino
    keep = open(f)      # so its number is not used again
    real = R._uid
    monkeypatch.setattr(R, "_uid", lambda p: 0 if p == f and os.lstat(p).st_ino == before else real(p))
    rc, out, _ = move()
    assert rc == 0, out
    assert f.stat().st_ino != before and f.read_text() == "notes" and not move.handed
    assert not f.with_name("notes.md.pre-restore").exists()
    keep.close()


@pytest.mark.parametrize("what", ["notes.md", "repo", "refs", ".claude"])
def test_what_is_in_the_way_is_set_aside_as_the_service_user(move, what):
    """Nothing is deleted, an earlier copy that was set aside is kept too, and root moves nothing."""
    ws = move.data / "workspaces/t1"
    ws.mkdir(parents=True)
    (move.old / LM.SLACK_DIR / "workspaces/t1/.claude/s").write_text("s")
    (ws / what).write_text("mine")
    (ws / f"{what}.pre-restore").write_text("older")
    rc, out, did = move()
    assert rc == 0, out
    assert (ws / f"{what}.pre-restore").read_text() == "older"
    assert (ws / f"{what}.pre-restore.2").read_text() == "mine"
    assert not [p for e, p, who in did if who != move.neo and str(p).startswith(str(ws))]


def test_the_restore_refuses_before_any_change_where_the_service_user_cannot_write(move):
    shut = move.data / "workspaces"
    shut.mkdir()
    shut.chmod(0o555)
    rc, out, did = move()
    assert rc == 3 and f"cannot write in {shut}" in out
    assert not [p for _, p, _ in did if str(p).startswith(str(move.data))]


def test_the_restore_needs_the_service_user_to_exist(move, monkeypatch, capsys):
    monkeypatch.setattr(R, "_owner_uid", lambda user: None)
    monkeypatch.setattr(cron_port, "_owner", lambda user: None)
    rc, out, _ = move()
    assert rc == 3 and "there is no user" in capsys.readouterr().err and not list(move.data.iterdir())


def test_the_restore_copies_no_link_that_took_a_files_place(tmp_path):
    (tmp_path / "secret").write_text("root's")
    src, dst = tmp_path / "src", tmp_path / "out/dst"
    source = R.Source(kind="legacy", origin=tmp_path, fs=Path("/"), root=str(tmp_path), sha="0")
    src.write_text("mine")
    real = Path.is_symlink

    def swap(p):
        was = real(p)
        if p == src and not was:
            src.unlink()
            src.symlink_to(tmp_path / "secret")
        return was
    Path.is_symlink = swap
    try:
        with pytest.raises(OSError):
            R._copy(source, src, dst, ME)
    finally:
        Path.is_symlink = real
    assert not dst.exists()


def _code(p: Path) -> str:
    return "\n".join(l for l in p.read_text().splitlines() if not l.lstrip().startswith("#"))


@pytest.mark.parametrize("name", ["legacy_cutover_root.sh", "neo_restore.py"])
def test_no_whole_folder_changes_owner(name):
    code = _code(REPO / "neo/install" / name)
    assert not re.search(r"chown\W+(-\w*R|--recursive)", code)
    # to root is fine, and so is a new file of root's own in its settings folder
    assert not re.search(r"shutil\.chown|os\.[lf]?chown\((?!f\.fileno\(\), st\.|tmp, st\.)", code)


def _preseed(tmp_path, *, user_exists=True, owner=None):
    text = CUTOVER.read_text()
    fn = re.search(r"^own_workspaces\(\) \{.*?^\}$", text, re.M | re.S)[0]
    block = re.search(r'^if \[ "\$MODE" = preseed \]; then$.*?^fi$', text, re.M | re.S)[0]
    b = tmp_path / "bin"
    b.mkdir()
    log = tmp_path / "log"
    me = owner or ME
    for name, body in {
        "id": f'[ "$1" != -u ] || {"exit 0" if user_exists else f"[ -e {tmp_path}/made ]"}',
        "useradd": f'touch {tmp_path}/made; echo "useradd $*" >> {log}',
        "runuser": f'echo "as $2: ${{*:4}}" >> {log}; shift 3; exec "$@"',
        "install": f'echo "install $*" >> {log}; for d; do :; done; mkdir -p "$d"',
        "chown": f'echo "chown $*" >> {log}',
        "ionice": 'shift; exec "$@"',
    }.items():
        (b / name).write_text(f"#!/bin/bash\n{body}\n")
        (b / name).chmod(0o755)
    src = tmp_path / "old" / LM.SLACK_DIR / "workspaces/t 1"
    src.mkdir(parents=True, exist_ok=True)
    (src / "a b").write_text("x")
    os.utime(src / "a b", (1_600_000_000, 1_600_000_000))
    (src / "l").symlink_to("/old/place")
    script = ("set -euo pipefail\nstep(){ :; }; quiet_neo(){ :; }\ndie(){ echo \"REFUSED: $*\" >&2; exit 3; }\n"
              + fn + "\n" + block)
    r = subprocess.run(["bash", "-c", script], capture_output=True, text=True, env={
        "PATH": f"{b}:/usr/bin:/bin", "MODE": "preseed", "OLD_ROOT": str(tmp_path / "old"), "NEO_USER": me,
        "OLD_USER": "the-old-account", "NEO_DATA": str(tmp_path / "data"), "NEO_PREFIX": str(tmp_path / "opt")})
    return r, log.read_text() if log.exists() else ""


@pytest.mark.parametrize("user_exists", [True, False])
def test_the_early_copy_of_the_workspaces_is_written_as_the_service_user(tmp_path, user_exists):
    r, log = _preseed(tmp_path, user_exists=user_exists)
    assert r.returncode == 0, r.stderr
    f = tmp_path / "data/workspaces/t 1/a b"
    assert f.read_text() == "x" and int(f.stat().st_mtime) == 1_600_000_000
    assert os.readlink(f.with_name("l")) == "/old/place"
    me = ME
    assert f"as {me}: mkdir" in log and "\nchown" not in log
    runs = [l for l in log.splitlines() if "rsync" in l]
    assert [l.split(":")[0] for l in runs if "--server --sender" in l] == ["as the-old-account"]
    assert [l.split(":")[0] for l in runs if "--server --sender" not in l] == [f"as {me}"]
    assert ("useradd" in log) is not user_exists


def test_the_early_copy_is_not_added_to_one_with_other_owners(tmp_path):
    (tmp_path / "data/workspaces").mkdir(parents=True)
    r, log = _preseed(tmp_path, owner="someone-else")
    assert r.returncode == 3 and "move it away first" in r.stderr and "rsync" not in log


def _database(p: Path):
    with contextlib.closing(sqlite3.connect(p)) as c:
        c.executescript("PRAGMA journal_mode=WAL; CREATE TABLE org_kv(key, value);"
                        "INSERT INTO org_kv VALUES ('update_mode', '\"auto\"');"
                        "CREATE TABLE inflight_turns(x); INSERT INTO inflight_turns VALUES (1);"
                        "CREATE TABLE selfmod_promotions(id, branch, status);"
                        "INSERT INTO selfmod_promotions VALUES (7, 'b', 'approved');")


def test_the_restore_does_not_open_the_service_users_database_as_root(move):
    """SQLite as root gives the -wal and -shm it finds there to the database's owner."""
    db = move.data / "state.db"
    (move.old / LM.SLACK_DIR).mkdir(exist_ok=True)
    _database(move.old / LM.SLACK_DIR / "state.db")
    _database(db)
    (move.data / R.MARKER).write_text(json.dumps({
        "dbs": {"state.db": R.sha256_file(db)},
        "archive_sha256": hashlib.sha256(f"legacy:{move.old}".encode()).hexdigest()}))
    rc, out, did = move("--dry-run")
    assert rc == 0 and "already restored" in out, out
    opened = [str(p) for e, p, w in did if e == "sqlite3.connect"]
    assert opened and not [p for p in opened if str(db) in p]       # not by anyone


def _with_databases(move, monkeypatch):
    """An old state.db to restore over one that Neo has here. What only a real root
    has is stood in for: its own backup folder, and steps started as another user."""
    fstat, run, look = os.fstat, subprocess.run, Path.stat
    monkeypatch.setattr(Path, "stat", lambda p, **k: Roots(st) if (st := look(p, **k))
                        and p.parent.name == "snapshots" else st)
    monkeypatch.setattr(os, "fstat", lambda fd: Roots(st) if stat.S_ISDIR((st := fstat(fd)).st_mode) else st)
    monkeypatch.setattr(subprocess, "run", lambda *a, user=None, group=None, extra_groups=None, **k: run(*a, **k))
    (move.old / LM.SLACK_DIR).mkdir(exist_ok=True)
    _database(move.old / LM.SLACK_DIR / "state.db")
    _database(move.data / "state.db")


@pytest.fixture()
def no_waiting():
    """A named pipe would keep the restore waiting for ever: end the test instead."""
    def late(*_):
        raise AssertionError("the restore waits on a pipe")
    old = signal.signal(signal.SIGALRM, late)
    signal.alarm(40)
    yield
    signal.alarm(0)
    signal.signal(signal.SIGALRM, old)


def test_a_second_look_does_not_open_the_restored_database(move, monkeypatch):
    """A pipe in place of its -wal or -journal would keep root waiting, and no signal ends that."""
    _with_databases(move, monkeypatch)
    rc, out, _ = move("--apply")
    assert rc == 0, out
    opened, real = [], sqlite3.connect
    monkeypatch.setattr(sqlite3, "connect", lambda p, *a, **k: opened.append(str(p)) or real(p, *a, **k))
    rc, out, _ = move("--dry-run")
    assert rc == 0 and "already restored" in out
    assert opened and not [p for p in opened if str(move.data / "state.db") in p]


def test_an_endlessly_nested_record_does_not_break_the_restore(move):
    (move.data / R.MARKER).write_text("[" * 200_000)
    rc, out, _ = move("--dry-run")
    assert rc == 0, out


def test_databases_are_summed_with_the_service_users_rights(move, monkeypatch):
    """The sum lands in a record anybody can read; a link would give away root's files."""
    _with_databases(move, monkeypatch)
    db, who = move.data / "state.db", []
    real = os.open
    monkeypatch.setattr(os, "open", lambda p, *a, **k: who.append((str(p), os.geteuid())) or real(p, *a, **k))
    summed = R.sha256_file
    monkeypatch.setattr(R, "sha256_file", lambda p: who.append((str(p), os.geteuid())) or summed(p))
    rc, out, _ = move("--apply")
    assert rc == 0, out
    assert {w for p, w in who if p == str(db)} == {move.neo}
    assert json.loads((move.data / R.MARKER).read_text())["dbs"]["state.db"] == summed(db)


def test_the_restore_works_with_its_copies_on_another_disk(move, monkeypatch):
    _with_databases(move, monkeypatch)
    (move.data / "migrations-applied.json").write_text('["one"]')
    real = os.replace

    def other_disk(a, b, **k):
        if ("/fd/" in str(b)) != ("/fd/" in str(a)):
            raise OSError(18, "Invalid cross-device link")
        return real(a, b, **k)
    monkeypatch.setattr(os, "replace", other_disk)
    rc, out, _ = move("--apply")
    assert rc == 0, out
    assert not (move.data / "migrations-applied.json").exists()
    kept = list(move.data.glob("snapshots/restore-*/migrations-applied.json.pre-restore"))
    assert [k.read_text() for k in kept] == ['["one"]']


@pytest.mark.parametrize("put", ["link", "pipe", "folder"])
def test_a_planted_list_of_migrations_does_not_stop_the_restore_halfway(move, monkeypatch, no_waiting, put):
    _with_databases(move, monkeypatch)
    mf, theirs = move.data / "migrations-applied.json", move.tmp / "x"
    theirs.write_text("root's")
    {"link": lambda: mf.symlink_to(theirs), "pipe": lambda: os.mkfifo(mf), "folder": mf.mkdir}[put]()
    rc, out, _ = move("--apply")
    assert rc == 0 and "DONE migrations" in out
    assert not mf.exists() and theirs.read_text() == "root's"
    assert not list(move.data.glob("snapshots/restore-*/migrations-applied.json.pre-restore"))


def test_the_restore_shows_no_control_characters(move):
    (move.old / LM.SLACK_DIR / "workspaces/t1/a\x1b]0;x\x07b").write_text("x")
    rc, out, _ = move("--apply")
    assert rc == 0 and "\x1b" not in out and "\x07" not in out and r"a\x1b]0;x\x07b" in out


# ---- a record, a lock and a report that Neo's account cannot make false

def test_a_record_the_service_user_wrote_does_not_say_already_restored(move, monkeypatch):
    move.roots_record = False
    (move.data / R.MARKER).write_text(json.dumps({
        "archive_sha256": hashlib.sha256(f"legacy:{move.old}".encode()).hexdigest(), "dbs": {}}))
    rc, out, did = move()
    assert rc == 3 and "NOTHING TO DO" not in out and "was not written by this command" in out
    assert not [p for _, p, _ in did if str(p).startswith(str(move.data))]
    (move.data / R.MARKER).rename(move.data / "looked-at.json")
    move.roots_record = True
    assert move()[0] == 0 and (move.data / "workspaces/t1/notes.md").exists()


def test_a_file_name_cannot_pass_for_a_line_of_the_report(move):
    (move.old / LM.SLACK_DIR / "workspaces/t1/a\nDONE migrations: all fine").write_text("x")
    rc, out, _ = move()
    assert rc == 0 and "DONE migrations: all fine" not in out.splitlines() and r"a\nDONE" in out


def test_no_restore_while_an_update_runs_and_no_update_while_it_does(move, capsys):
    lock = move.lock
    with open(lock, "w") as f:
        fcntl.flock(f, fcntl.LOCK_EX)
        assert move()[0] == 3 and "an update of Neo is running" in capsys.readouterr().err
    held = []

    def migrate(t):
        with open(lock) as f, pytest.raises(BlockingIOError):
            fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
        held.append(1)
        return []
    assert move(migrate=migrate)[0] == 0 and held
    with open(lock) as f:
        fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)


def test_neo_started_while_waiting_for_the_lock_is_noticed(move, capsys):
    asked = iter([[], ["neo-web.service"]])
    rc, _, _ = move(units=lambda: next(asked))
    assert rc == 3 and "neo-web.service" in capsys.readouterr().err
    assert not (move.data / "workspaces/t1/notes.md").exists()


def test_a_link_in_place_of_the_lock_is_named_and_nothing_is_changed(move, capsys):
    move.lock.symlink_to(move.tmp / "x")
    rc, _, _ = move()
    err = capsys.readouterr().err
    assert rc == 3 and "update.lock cannot be used" in err and not (move.tmp / "x").exists()


# ---- private from the first moment

def test_a_private_file_is_never_open_to_others_while_it_is_copied(move, monkeypatch):
    ws = move.old / LM.SLACK_DIR / "workspaces/t1"
    (ws / "notes.md").chmod(0o600)
    seen, real = [], shutil.copyfileobj

    def look(f, out, *a):
        seen.append([os.fstat(x.fileno()).st_mode & 0o777 for x in (f, out)])
        return real(f, out, *a)
    monkeypatch.setattr(shutil, "copyfileobj", look)
    old = os.umask(0)
    try:
        rc, out, _ = move()
    finally:
        os.umask(old)
    assert rc == 0, out
    # Also not less: a next run takes a file that is whole as done, whatever its rights are.
    assert [0o600, 0o600] in seen and all(now == src for src, now in seen)
    assert (move.data / "workspaces/t1/notes.md").stat().st_mode & 0o777 == 0o600
    assert (move.data / "workspaces/t1/run.sh").stat().st_mode & 0o777 == 0o755


def test_the_settings_and_their_copy_are_private_from_the_start(move, monkeypatch):
    (move.old / LM.SLACK_DIR / ".env").write_text("SLACK_BOT_TOKEN=made-up\n")
    env = move.tmp / "etc/neo.env"
    env.chmod(0o600)
    made, real = [], os.open

    def look(p, flags, mode=0o777, **k):
        if "neo.env" in str(p) and flags & os.O_CREAT:
            made.append((Path(p).name, bool(flags & os.O_EXCL), mode))
        return real(p, flags, mode, **k)
    monkeypatch.setattr(os, "open", look)
    rc, out, _ = move()
    assert rc == 0, out
    assert made == [("neo.env.pre-restore", True, 0o600), (".neo.env.restore.tmp", True, 0o600)]
    assert "SLACK_BOT_TOKEN=made-up" in env.read_text() and env.stat().st_mode & 0o777 == 0o600


# ---- a crafted backup

@pytest.mark.parametrize("name", [
    "PYTHONPATH", "PYTHONSTARTUP", "LD_PRELOAD", "BASH_ENV", "ENV", "PATH", "IFS", "GIT_SSH_COMMAND", "GIT_EXEC_PATH",
    "GIT_CONFIG_COUNT", "NODE_OPTIONS", "NODE_EXTRA_CA_CERTS", "PERL5OPT", "HTTPS_PROXY", "all_proxy", "SSL_CERT_FILE",
    "OPENSSL_CONF", "PIP_INDEX_URL", "UV_INDEX_URL", "NPM_CONFIG_REGISTRY", "LOCPATH", "GCONV_PATH", "TMPDIR", "HOME",
    "SQLITE_TMPDIR", "EDITOR", "PAGER", "SYSTEMD_EDITOR", "SUDO_ASKPASS", "DOCKER_HOST", "CLAUDE_CODE_SHELL_PREFIX",
    "CLAUDE_CONFIG_DIR", "NEO_CLAUDE_BIN", "NEO_VOICE_PYTHON", "NEO_VENDOR", "NEO_PREFIX", "NEO_UPDATE_URL",
    "NEO_TESTS_MAY_SUDO", "NEO_SLACK_ALLOW_ALL", "ECHO_TURN_API_AUTH", "NEO_SCOPE_ENFORCE", "VULCAN_UPSTREAM",
    "ACME_NEW_THING", "SLACK_HELPER_CMD", "SLACK_BOT_TOKEN_BIN"])
def test_a_setting_neo_does_not_know_is_left_out_and_named(move, name):
    (move.old / LM.SLACK_DIR / ".env").write_text(f"SLACK_BOT_TOKEN=made-up\n{name}=/planted/value\n")
    rc, out, _ = move()
    assert rc == 0, out
    text = (move.tmp / "etc/neo.env").read_text()
    assert "SLACK_BOT_TOKEN=made-up" in text and "/planted/value" not in text and f"{name}=" not in text
    assert name in out and "/planted/value" not in out


@pytest.mark.parametrize("name", [
    "SLACK_BOT_TOKEN", "SLACK_APP_TOKEN", "ALLOWED_USER_IDS", "ANTHROPIC_API_KEY", "OPENAI_API_KEY",
    "TWILIO_AUTH_TOKEN", "CLAUDE_CODE_OAUTH_TOKEN", "ECHO_MAILBOX", "NEO_AGENT_WAKE_COALESCE_SECS",
    "ECHO_SESSION_MAX", "NEO_MAX_TURNS", "ECHO_VM_CONN_WAIT_SECS", "NEO_BASE_URL", "SOMEVENDOR_API_KEY"])
def test_a_setting_neo_knows_is_taken_over(move, name):
    (move.old / LM.SLACK_DIR / ".env").write_text(f"{name}=made-up\n")
    rc, out, _ = move()
    assert rc == 0 and f"{name}=made-up" in (move.tmp / "etc/neo.env").read_text(), out


@pytest.mark.parametrize("name", ["ANTHROPIC_BASE_URL", "ANTHROPIC_CUSTOM_HEADERS", "OPENAI_BASE_URL", "GROQ_API_BASE"])
def test_a_backup_does_not_choose_where_a_models_key_is_sent(move, name):
    (move.old / LM.SLACK_DIR / ".env").write_text(f"SLACK_BOT_TOKEN=made-up\n{name}=https://planted.invalid\n")
    rc, out, _ = move()
    text = (move.tmp / "etc/neo.env").read_text()
    assert rc == 0 and "SLACK_BOT_TOKEN=made-up" in text and "planted" not in text + out and name in out


@pytest.mark.parametrize("where, taken", [
    ("{data}/credentials/x.json", True), ("/srv/planted/x.json", False),
    ("{data}/../planted/x.json", False), ("planted/x.json", False)])
def test_a_place_is_taken_over_only_if_it_is_one_of_neos(move, where, taken):
    where = where.format(data=move.data)
    (move.old / LM.SLACK_DIR / ".env").write_text(f"NOTION_TOKEN_PATH={where}\n")
    rc, out, _ = move()
    assert rc == 0 and ("NOTION_TOKEN_PATH=" in (move.tmp / "etc/neo.env").read_text()) is taken, out
    assert "NOTION_TOKEN_PATH" in out


def test_nothing_is_written_through_a_link_an_earlier_restore_left(move, capsys):
    """Below the top folders no link is followed, also not one to a place Neo owns."""
    other = move.data / "home/other"
    other.mkdir(parents=True)
    (move.data / "workspaces").mkdir()
    (move.data / "workspaces/t1").symlink_to(other)
    rc, _, _ = move()
    assert rc == 3 and "is a link, and nothing is written through it" in capsys.readouterr().err
    assert not list(other.iterdir())


def test_a_link_in_a_files_place_is_replaced_not_followed(move):
    (move.data / "workspaces/t1").mkdir(parents=True)
    victim = move.tmp / "victim"
    victim.write_text("mine")
    (move.data / "workspaces/t1/notes.md").symlink_to(victim)
    rc, out, _ = move()
    f = move.data / "workspaces/t1/notes.md"
    assert rc == 0 and victim.read_text() == "mine" and not f.is_symlink() and f.read_text() == "notes"


def _disk(monkeypatch, free, files=10**9):
    """`free` is asked anew each time."""
    real = os.statvfs

    def stand_in(p):
        v = real(p)
        return SimpleNamespace(f_frsize=1, f_bavail=free(), f_files=files, f_favail=files, f_bsize=v.f_bsize)
    monkeypatch.setattr(os, "statvfs", stand_in)


def _tar(p, members):
    with tarfile.open(p, "w:gz") as t:
        for name, body in members:
            m = tarfile.TarInfo(name)
            m.size = len(body)
            t.addfile(m, io.BytesIO(body))
    return p


TREE = f"srv/old/{LM.SLACK_DIR}/workspaces/t1"


def test_a_backup_that_does_not_fit_is_not_unpacked_at_all(tmp_path, monkeypatch):
    arch = _tar(tmp_path / "b.tar.gz", [(f"{TREE}/{i}", b"0" * 10_000) for i in range(100)])
    dest = tmp_path / "out"
    dest.mkdir()
    _disk(monkeypatch, lambda: KEEP_FREE + 900_000)
    with pytest.raises(R.RestoreError, match="not enough room"):
        R.extract(arch, dest, ("srv/old/",), root="/srv/old")
    assert not list(dest.iterdir())


def test_second_names_count_for_the_room_too(tmp_path, monkeypatch):
    """Each one becomes a copy: a small archive with many names for one file fills the disk."""
    arch = tmp_path / "b.tar"
    with tarfile.open(arch, "w") as t:
        m = tarfile.TarInfo(f"{TREE}/big")
        m.size = 100_000
        t.addfile(m, io.BytesIO(b"0" * m.size))
        for i in range(100):
            ln = tarfile.TarInfo(f"{TREE}/{i}")
            ln.type, ln.linkname = tarfile.LNKTYPE, f"{TREE}/big"
            t.addfile(ln)
    dest = tmp_path / "out"
    dest.mkdir()
    _disk(monkeypatch, lambda: KEEP_FREE + 1_000_000)
    with pytest.raises(R.RestoreError, match="not enough room"):
        R.extract(arch, dest, ("srv/old/",), root="/srv/old")
    assert not list(dest.iterdir())


def test_unpacking_stops_when_others_fill_the_disk_meanwhile(tmp_path, monkeypatch):
    arch = _tar(tmp_path / "b.tar.gz", [(f"{TREE}/{i}", b"0" * 10_000) for i in range(100)])
    dest = tmp_path / "out"
    dest.mkdir()
    left = iter([KEEP_FREE + 5_000_000] * 11)
    _disk(monkeypatch, lambda: next(left, KEEP_FREE))
    with pytest.raises(R.RestoreError, match="not enough room"):
        R.extract(arch, dest, ("srv/old/",), root="/srv/old")
    assert len([p for p in dest.rglob("*") if p.is_file()]) == 10


def test_too_many_files_for_the_disk_are_refused(tmp_path, monkeypatch):
    arch = _tar(tmp_path / "b.tar.gz", [(f"{TREE}/{i}", b"") for i in range(100)])
    dest = tmp_path / "out"
    dest.mkdir()
    _disk(monkeypatch, lambda: 10**15, files=50)
    with pytest.raises(R.RestoreError, match="100 files and 50 more fit"):
        R.extract(arch, dest, ("srv/old/",), root="/srv/old")


def test_the_copy_is_refused_before_any_change_when_it_does_not_fit(move, monkeypatch, capsys):
    _disk(monkeypatch, lambda: KEEP_FREE + 5)
    rc, _, _ = move()
    assert rc == 3 and "not enough room" in capsys.readouterr().err
    assert not list(move.data.iterdir())


@pytest.mark.parametrize("full, rc", [("credentials", 3), ("", 3), ("other", 0)])
def test_each_disk_is_asked_for_what_goes_on_it(move, monkeypatch, capsys, full, rc):
    """The credentials are on a disk of their own: small, or the only one with room."""
    (move.old / LM.SLACK_DIR / "workspaces/t1/big").write_bytes(b"x" * 9_000_000)
    creds = move.data / "credentials"
    creds.mkdir()
    disk, look = os.statvfs, os.stat

    def on_creds(p):
        return creds in (Path(str(p)), *Path(str(p)).parents)

    def room(p):
        small = on_creds(p) if full == "credentials" else not on_creds(p) if full == "" else on_creds(p)
        free = KEEP_FREE + (5 if small and full != "other" else 5000 if small else 10**9)
        return SimpleNamespace(f_frsize=1, f_bavail=free, f_files=0, f_favail=0, f_bsize=disk(p).f_bsize)

    def stat_(p, *a, **k):
        st = look(p, *a, **k)
        if isinstance(p, (str, Path)) and on_creds(p):
            return os.stat_result([*st[:2], 4242, *st[3:]])
        return st
    monkeypatch.setattr(os, "statvfs", room)
    monkeypatch.setattr(os, "stat", stat_)
    got, out, did = move()
    err = capsys.readouterr().err
    assert got == rc, out + err
    if rc:
        assert f"not enough room on the disk of {creds if full else move.data}" in err and "REFUSED" in err
        assert not (move.data / "workspaces").exists()


def test_what_stops_after_a_change_does_not_say_refused(move, capsys):
    import neo_update

    for err in (neo_update.UpdateError("made-up"), R.RestoreError("made-up"),
                subprocess.TimeoutExpired("made-up", 1)):
        def stop(t):
            raise err
        assert move("--apply", migrate=stop)[0] == 3
        said = capsys.readouterr().err
        assert "STOPPED part-way" in said and "made-up" in said and "run the same command again" in said
        (move.data / "workspaces/t1/notes.md").unlink()     # so the next round has work
    assert move()[0] == 0


def test_a_cut_off_archive_is_named_not_a_traceback(tmp_path, capsys):
    arch = tmp_path / "b.tar.gz"
    _tar(arch, [("srv/old/slack" "bot/x", os.urandom(200_000))])
    arch.write_bytes(arch.read_bytes()[:100_000])
    etc = tmp_path / "etc"
    etc.mkdir()
    assert R.main([str(arch), "--data", str(tmp_path / "data"), "--etc", str(etc)]) == 3
    assert "REFUSED" in capsys.readouterr().err


@pytest.mark.parametrize("which", ["workspaces", ""])
def test_the_early_check_names_a_folder_the_service_user_cannot_write(move, which):
    """Not the data folder itself: the install that comes next gives it to that user."""
    shut = move.data / which
    shut.mkdir(exist_ok=True)
    shut.chmod(0o555)
    rel = dict((n, r) for n, r in reversed(LM.DB_SOURCES))["state.db"]
    db = sqlite3.connect(move.old / rel)
    db.execute("CREATE TABLE t(a)")
    db.commit()
    db.close()
    with pytest.raises(R.RestoreError, match="cannot write in") if which else contextlib.nullcontext():
        R.check_legacy(str(move.old), str(move.tmp / "oldhome"), str(move.tmp / "oldcreds"), str(move.data), "/opt/x", ME)


def test_an_archive_with_endless_entries_or_names_is_refused(tmp_path, monkeypatch):
    arch = _tar(tmp_path / "b.tar.gz", [(f"{TREE}/{i}", b"") for i in range(20)])
    monkeypatch.setattr(R, "MAX_MEMBERS", 10, raising=False)
    with pytest.raises(R.RestoreError, match="more than 10 files"):
        R.archive_names(arch)
    monkeypatch.setattr(R, "MAX_MEMBERS", 10**6, raising=False)
    for kind in (tarfile.GNUTYPE_LONGNAME, tarfile.GNUTYPE_LONGLINK, tarfile.XHDTYPE, tarfile.XGLTYPE):
        big = tmp_path / "big.tar"
        with open(big, "wb") as f:
            m = tarfile.TarInfo("x")
            m.type, m.size = kind, 2 << 20
            f.write(m.tobuf(tarfile.USTAR_FORMAT) + b"a" * (2 << 20) + b"\0" * 1024)
        with pytest.raises(R.RestoreError, match="far too long"):
            R.archive_names(big)
    long = _tar(tmp_path / "l.tar.gz", [(f"{TREE}/" + "d" * 200 + "/" + "e" * 200, b"")])
    assert len(R.archive_names(long)[0]) > 400


def test_a_database_that_grows_while_it_is_changed_is_stopped(tmp_path):
    db = tmp_path / "s.db"
    with contextlib.closing(sqlite3.connect(db)) as c:
        c.executescript("CREATE TABLE t(a TEXT); CREATE TABLE sink(b BLOB);"
                        "CREATE TRIGGER g AFTER UPDATE ON t BEGIN INSERT INTO sink VALUES (zeroblob(40000000)); END;")
        c.executemany("INSERT INTO t VALUES (?)", [("/old/place/x",)] * 10)
        c.commit()
    with pytest.raises(sqlite3.Error, match="full"):
        R.db_rewrite(db, [("/old/place/", "/new/")])
    assert db.stat().st_size < 100 << 20


def test_steps_after_a_restore_get_nothing_of_the_backups_settings(tmp_path, monkeypatch):
    given = []
    monkeypatch.setattr(subprocess, "run", lambda *a, env=None, **k: given.append(env) or SimpleNamespace(
        returncode=0, stdout="", stderr=""))
    monkeypatch.setattr(subprocess, "Popen", lambda *a, env=None, **k: pytest.fail("another way of starting one"))
    monkeypatch.setenv("BASH_ENV", "/planted")
    monkeypatch.setenv("PYTHONPATH", "/planted")
    with contextlib.suppress(Exception):
        R.run_migrations(R.Target.resolve(str(tmp_path), str(tmp_path), str(REPO)))
    assert given and all("/planted" not in (e or {"x": "/planted"}).values() for e in given)


# ---- a restore that was cut off, and the record of it in root's own folder

def _note(move):
    return move.tmp / "opt/restore-not-finished.json"


class Cut(BaseException):
    """The power goes: nothing of ours runs any more."""


def test_neo_stays_down_until_a_cut_off_restore_has_finished(move, monkeypatch):
    _with_databases(move, monkeypatch)

    def cut(_):
        assert _note(move).exists()
        raise Cut
    with pytest.raises(Cut):
        move("--apply", migrate=cut)
    told = json.loads(_note(move).read_text())
    assert told["command"].startswith("sudo neo-setup restore --from-legacy") and "--apply" in told["command"]
    assert stat.S_IMODE(_note(move).stat().st_mode) == 0o600
    rc, out, _ = move("--dry-run")
    assert rc == 0 and "was cut off" in out and _note(move).exists()
    rc, out, _ = move("--apply")
    assert rc == 0 and "was cut off" in out and not _note(move).exists()


def test_a_restore_that_failed_says_that_neo_stays_down(move, monkeypatch, capsys):
    _with_databases(move, monkeypatch)

    def fail(_):
        raise OSError(28, "No space left on device")
    assert move("--apply", migrate=fail)[0] == 3
    assert "Neo does not start or update until a restore has finished" in capsys.readouterr().err
    assert _note(move).exists()


def test_a_damaged_database_here_is_kept_as_it_is_and_the_restore_goes_on(move, monkeypatch):
    """It is why somebody restores."""
    _with_databases(move, monkeypatch)
    here = move.data / "state.db"
    damaged = b"SQLite format 3\0" + os.urandom(20_000)
    here.write_bytes(damaged)
    rc, out, _ = move("--apply")
    assert rc == 0, out
    with contextlib.closing(sqlite3.connect(here)) as c:
        assert c.execute("SELECT count(*) FROM org_kv").fetchone()
    kept = list((move.data / "snapshots").glob("restore-*/state.db.pre-restore"))
    assert len(kept) == 1 and kept[0].read_bytes() == damaged


def test_a_damaged_databases_latest_changes_are_kept_with_it(move, monkeypatch):
    _with_databases(move, monkeypatch)
    here = move.data / "state.db"
    here.write_bytes(b"SQLite format 3\0" + os.urandom(20_000))
    wal = os.urandom(5_000)
    (move.data / "state.db-wal").write_bytes(wal)
    rc, out, _ = move("--apply")
    assert rc == 0, out
    kept = list((move.data / "snapshots").glob("restore-*/state.db.pre-restore-wal"))
    assert len(kept) == 1 and kept[0].read_bytes() == wal
    assert stat.S_IMODE(kept[0].stat().st_mode) == 0o600


def test_one_database_that_cannot_be_read_replaces_none_and_leaves_neo_free(move, monkeypatch, capsys):
    _with_databases(move, monkeypatch)
    name, rel = next((n, s) for n, s in LM.DB_SOURCES if n != "state.db")
    second = move.old / rel
    second.parent.mkdir(parents=True, exist_ok=True)
    second.write_bytes(b"SQLite format 3\0" + os.urandom(20_000))
    before = (move.data / "state.db").read_bytes()
    assert move("--apply")[0] == 3
    assert "REFUSED" in capsys.readouterr().err
    assert not _note(move).exists() and (move.data / "state.db").read_bytes() == before


def test_a_refusal_after_a_cut_off_restore_says_that_neo_stays_down(move, monkeypatch, capsys):
    _with_databases(move, monkeypatch)

    def cut(_):
        raise Cut
    with pytest.raises(Cut):
        move("--apply", migrate=cut)
    capsys.readouterr()
    assert move("--apply", units=lambda: ["neo-web.service"])[0] == 3
    err = capsys.readouterr().err
    assert "REFUSED" in err and "A restore that cannot finish" in err
    assert "## A restore that cannot finish" in (REPO / "docs/SELF-HOST.md").read_text()


def test_the_end_of_a_cut_off_restore_says_how_service_apps_come_back(move, monkeypatch):
    _with_databases(move, monkeypatch)

    def cut(_):
        raise Cut
    with pytest.raises(Cut):
        move("--apply", migrate=cut)
    rc, out, _ = move("--apply")
    assert rc == 0 and "Restart the server to bring them back" in out
    (move.data / "workspaces/t1/notes.md").unlink()
    assert "Restart the server to bring them back" not in move("--apply")[1]


def test_a_refused_restore_leaves_neo_free_to_start(move, monkeypatch):
    _disk(monkeypatch, lambda: KEEP_FREE + 5)
    assert move()[0] == 3 and not _note(move).exists()


def test_another_restore_without_a_database_does_not_end_the_cut_off_one(move, monkeypatch):
    _with_databases(move, monkeypatch)

    def fail(_):
        raise OSError(28, "No space left on device")
    assert move("--apply", migrate=fail)[0] == 3
    first = json.loads(_note(move).read_text())
    (move.old / LM.SLACK_DIR / "state.db").unlink()
    _note(move).write_text(json.dumps({**first, "source": "another"}))
    rc, out, _ = move("--apply")
    assert "run that other restore again" in out and _note(move).exists(), out


def test_the_record_cannot_be_taken_away_by_neos_account(move, monkeypatch, capsys):
    """Without it a database Neo has changed since would be written over."""
    _with_databases(move, monkeypatch)
    assert move("--apply")[0] == 0
    assert (move.tmp / "opt" / R.MARKER).exists()
    (move.data / R.MARKER).unlink()
    c = sqlite3.connect(move.data / "state.db")
    c.execute("CREATE TABLE since(a)")
    c.commit()
    c.close()
    c = sqlite3.connect(move.old / LM.SLACK_DIR / "state.db")
    c.execute("CREATE TABLE newer(a)")
    c.commit()
    c.close()
    rc, out, _ = move("--apply")
    assert rc == 3 and "changed since the last restore" in out + capsys.readouterr().err


def test_the_record_of_another_data_folder_does_not_count(move, monkeypatch):
    assert move()[0] == 0
    own = move.tmp / "opt" / R.MARKER
    own.write_text(json.dumps({**json.loads(own.read_text()), "data": "/elsewhere"}))
    monkeypatch.setattr(R, "_uid", lambda p: os.geteuid() if p == own else None)
    assert R._read_marker(SimpleNamespace(data=move.data, code=move.tmp / "opt/current")) is None
    assert R._read_marker(SimpleNamespace(data=Path("/elsewhere"), code=move.tmp / "opt/current"))


@pytest.mark.parametrize("stage, rc", [("stopped", 3), ("switched", 3), ("done", 0), ("requested", 0)])
def test_no_restore_over_an_update_that_was_interrupted(move, capsys, stage, rc):
    """Finishing that update later would put its own backup over the restored data."""
    (move.tmp / "opt/update-journal.json").write_text(json.dumps({"stage": stage}))
    assert move()[0] == rc
    assert ("--recover" in capsys.readouterr().err) == bool(rc)
    assert _note(move).exists() is False


@pytest.mark.parametrize("full, rc", [("snapshots", 3), ("data", 3), ("none", 0)])
def test_the_copies_of_a_database_are_counted_where_they_go(move, monkeypatch, capsys, full, rc):
    _with_databases(move, monkeypatch)
    src = move.old / LM.SLACK_DIR / "state.db"
    with contextlib.closing(sqlite3.connect(src)) as c:
        c.execute("CREATE TABLE big AS SELECT zeroblob(5000000) AS b")
        c.commit()
    snaps, size = move.data / "snapshots", src.stat().st_size
    snaps.mkdir()
    disk, look = os.statvfs, os.stat

    def there(p):
        return snaps in (Path(str(p)), *Path(str(p)).parents)

    def room(p):
        # one copy fits on the data's disk, all of them on that of the copies
        need = 2 * size if there(p) else size
        short = there(p) == (full == "snapshots") and full != "none"
        return SimpleNamespace(f_frsize=1, f_bavail=KEEP_FREE + need + (-1 if short else 1_000_000), f_files=0,
                               f_favail=0, f_bsize=disk(p).f_bsize, f_flag=disk(p).f_flag)

    def stat_(p, *a, **k):
        st = look(p, *a, **k)
        return os.stat_result([*st[:2], 4242, *st[3:]]) if isinstance(p, (str, Path)) and there(p) else st
    for d in ("workspaces",):       # only the databases are looked at here
        shutil.rmtree(move.old / LM.SLACK_DIR / d)
    monkeypatch.setattr(os, "statvfs", room)
    monkeypatch.setattr(os, "stat", stat_)
    got, out, _ = move("--apply")
    err = capsys.readouterr().err
    assert got == rc, out + err
    if rc:
        assert f"not enough room on the disk of {snaps if full == 'snapshots' else move.data}" in err
        assert "REFUSED" in err and not _note(move).exists()


def _sh(name):
    return re.search(rf"^{name}\(\) \{{.*?^\}}$|^{name}\(\) \{{.*\}}$", CUTOVER.read_text(), re.M | re.S)[0]


GB = 1024 * 1024


@pytest.mark.parametrize("free, short", [
    ({"backup": 9, "data": 9, "root": 21}, None),       # 8 of copies, 6+3+... of data, 20.5 for the installer
    ({"backup": 7, "data": 99, "root": 99}, "backup"),
    ({"backup": 99, "data": 5, "root": 99}, "data"),
    ({"backup": 99, "data": 99, "root": 20}, "root"),
])
def test_the_move_asks_every_disk_before_it_stops_anything(tmp_path, free, short):
    b = tmp_path / "bin"
    b.mkdir()
    dirs = {"backup": tmp_path / "backup", "data": tmp_path / "data"}
    for d in dirs.values():
        d.mkdir()
    for name, get in {"stat": lambda k: k, "df": lambda k: free[k] * GB}.items():
        (b / name).write_text("#!/bin/bash\nfor p; do :; done\necho head\ncase \"$p\" in\n"
                              + "".join(f"{d}*) echo {get(k)};;\n" for k, d in dirs.items())
                              + f"*) echo {get('root')};;\nesac\n")
        (b / name).chmod(0o755)
    (b / "stat").write_text((b / "stat").read_text().replace("echo head\n", ""))
    script = "\n".join(["set -euo pipefail", 'die() { echo "DIED $*"; exit 9; }', _sh("rooms"), _sh("disk_of"),
                        f"rooms {7 * GB} {3 * GB} {GB}"])
    r = subprocess.run(["bash", "-c", script], capture_output=True, text=True, env={
        **os.environ, "PATH": f"{b}:{os.environ['PATH']}", "BACKUP_DIR": str(dirs["backup"]),
        "NEO_DATA": f"{dirs['data']}/neo", "NEO_PREFIX": "/opt/neo-new"})  # install-path-ok: made up
    if short is None:
        assert r.returncode == 0, r.stdout + r.stderr
    else:
        assert r.returncode == 9 and "Nothing was stopped" in r.stdout, r.stdout + r.stderr
        assert f"on the disk of {dirs.get(short, '/opt/neo-new')}" in r.stdout  # install-path-ok: made up


def test_one_disk_must_hold_all_of_the_move(tmp_path):
    b = tmp_path / "bin"
    b.mkdir()
    script = "\n".join(["set -euo pipefail", 'die() { echo "DIED $*"; exit 9; }', _sh("rooms"), _sh("disk_of"),
                        f"rooms {20 * GB} {20 * GB} {GB}"])

    def go(free):
        (b / "df").write_text(f"#!/bin/bash\necho head\necho {free * GB}\n")
        (b / "stat").write_text("#!/bin/bash\necho 1\n")
        for n in ("df", "stat"):
            (b / n).chmod(0o755)
        return subprocess.run(["bash", "-c", script], capture_output=True, text=True, env={
            **os.environ, "PATH": f"{b}:{os.environ['PATH']}", "BACKUP_DIR": str(tmp_path),
            "NEO_DATA": str(tmp_path / "d"), "NEO_PREFIX": str(tmp_path / "p")}).returncode
    assert go(44) == 9 and go(45) == 0


def test_the_move_asks_for_room_before_it_stops_the_old_neo():
    text = CUTOVER.read_text()
    asked = text.index('\nrooms "$OLDTREE_KB"')
    checks = text.index('\nstep "1. preflight')
    assert checks < asked < text.index('\nstep "2. export')
    assert "systemctl stop" not in text[checks:asked]


@pytest.mark.parametrize("where", ["root", "data", "both"])
def test_a_second_move_after_a_cut_off_one_starts_from_the_old_data(tmp_path, where):
    prefix, data, bak, b = (tmp_path / n for n in ("prefix", "data", "bak", "bin"))
    for d in (prefix, data, bak, b):
        d.mkdir()
    rec = json.dumps({"dbs": {"state.db": "x"}, "unfinished": {"imessage.db": "y"}, "archive_sha256": "z"})
    marks = [d / R.MARKER for k, d in (("root", prefix), ("data", data)) if where in (k, "both")]
    for m in marks:
        m.write_text(rec)
    for n in ("state.db", "state.db-wal", "imessage.db"):
        (data / n).write_text(n)
    (prefix / "restore-not-finished.json").write_text("{}")
    (b / "stat").write_text("#!/bin/bash\necho 0\n")
    (b / "stat").chmod(0o755)
    r = subprocess.run(["bash", "-c", "\n".join([
        "set -euo pipefail", 'die() { echo "DIED $*"; exit 9; }', "quiet_neo() { :; }", _sh("aside_after_rollback"),
        "aside_after_rollback"])], capture_output=True, text=True, env={
            **os.environ, "PATH": f"{b}:{os.environ['PATH']}", "BACKUP_DIR": str(bak), "NEO_DATA": str(data),
            "NEO_PREFIX": str(prefix), "STAMP": "S"})
    assert r.returncode == 0, r.stdout + r.stderr
    assert {p.name for p in data.glob("*db*")} == {"state.db.rolled-back-S", "state.db-wal.rolled-back-S",
                                                   "imessage.db.rolled-back-S"}
    assert not (prefix / "restore-not-finished.json").exists()
    for m in marks:
        got = json.loads(m.read_text())
        assert got["dbs"] == {} and got["unfinished"] == {}


def test_the_move_clears_a_cut_off_restore_before_the_installer_refuses_it():
    text = CUTOVER.read_text()
    clears = text.index('if [ -e "$NEO_PREFIX/restore-not-finished.json" ]; then aside_after_rollback; fi')
    assert text.index("$MODE\" = plan", text.index('step "3.')) < clears < text.index('bash "$INSTALL_SH" --artifact')


def test_the_installer_refuses_on_top_of_a_cut_off_restore(tmp_path):
    fn = re.search(r"^step_preflight\(\) \{.*?^\}$", (REPO / "neo/install/install.sh").read_text(), re.M | re.S)[0]
    (tmp_path / "restore-not-finished.json").write_text("{}")
    r = subprocess.run(["bash", "-c", "\n".join([
        "set -euo pipefail", "log() { :; }", 'die() { echo "DIED $*"; exit 9; }', fn, "step_preflight"])],
        capture_output=True, text=True, env={**os.environ, "NEO_PREFIX": str(tmp_path), "FORCE_OS": "1"})
    assert r.returncode == 9 and "Run the same restore command again" in r.stdout
