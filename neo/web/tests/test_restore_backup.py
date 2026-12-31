"""``neo-setup restore-backup``: the copy docs/SELF-HOST.md has you make by hand
can be put back, by the real script, without root (stand-ins for ``id``,
``runuser`` and ``systemctl``). Handing files to another account needs root and
is only checked through a recorded ``chown``."""
import os
import sqlite3
import stat
import subprocess
import sys
import time
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(REPO))
sys.path.insert(0, str(REPO / "neo/install"))

SECRET = "old-secret-value-1234"


def _exe(path, body):
    path.write_text("#!/bin/bash\n" + body + "\n")
    path.chmod(0o755)


def _db(path, word):
    from neo.core.storage import Store
    Store(path, _system_context=True)
    now = int(time.time())
    with sqlite3.connect(path) as c:
        c.execute("CREATE TABLE marker (word TEXT)")
        c.execute("INSERT INTO marker VALUES (?)", (word,))
        c.executemany("INSERT INTO scheduled_draft_sends (task_number, draft_id, send_at, created_at) "
                      "VALUES (1, ?, ?, 1)", [("late", now - 60), ("later", now + 9999)])
    c.close()


def _word(path):
    c = sqlite3.connect(path)
    try:
        return c.execute("SELECT word FROM marker").fetchone()[0]
    finally:
        c.close()


@pytest.fixture
def box(tmp_path, monkeypatch):
    """An installed, stopped Neo, and a by-hand backup of an earlier one."""
    etc, data, bin_, home, b = (tmp_path / n for n in ("etc", "var/neo", "bin", "opt/current", "backup"))
    for d in (etc, data / "credentials", data / "www", bin_, home / ".venv/bin",
              b / "etc", b / "data/credentials", b / "data/www", b / "apps", b / "private-apps"):
        d.mkdir(parents=True)
    b.chmod(0o700)
    (home / "neo").symlink_to(REPO / "neo")
    _exe(home / ".venv/bin/python", f'exec {sys.executable} "$@"')
    _exe(bin_ / "id", "echo 0")
    _exe(bin_ / "systemctl", f'cat {tmp_path}/active 2>/dev/null; exit 0')
    layout = f"NEO_HOME={home}\nNEO_DATA={data}\nNEO_CREDS_DIR={data}/credentials\nNEO_STATE_DB={data}/state.db\n"
    (etc / "neo.env").write_text(layout + "VULCAN_PUBLIC_URL=https://here.example\nVULCAN_SESSION_SECRET=new-one\n")
    (etc / "neo.env").chmod(0o640)
    (etc / "publisher.pub").write_text("installed key")
    (b / "etc/neo.env").write_text(
        layout.replace(str(home), "/somewhere/else")
        + f"VULCAN_PUBLIC_URL=https://old.example\nVULCAN_SESSION_SECRET={SECRET}\n"
          "LD_PRELOAD=/tmp/x.so\nNEO_MAX_UPLOAD_MB=77\n")
    (b / "etc/publisher.pub").write_text("old key")
    (b / "etc/extra.conf").write_text("mine")
    _db(data / "state.db", "installed")
    _db(b / "data/state.db", "backup")
    for d, w in ((data, "installed"), (b / "data", "backup")):
        (d / "www/index.html").write_text(w)
        (d / "credentials/k").write_text(w)
        (d / "credentials/k").chmod(0o600)
        (d / "update-status.json").write_text('{"current_version": "2026.12.1.1"}')
    (b / "data/update-request.json").write_text("{}")
    text = (REPO / "neo/install/neo-setup").read_text()
    for k, v in {"ETC": etc, "PREFIX": tmp_path / "opt", "HOME": home, "USER": "nobody-here"}.items():
        text = text.replace(f"@NEO_{k}@", str(v))

    def run(*args):
        return subprocess.run(["bash", "-c", text, "neo-setup", "restore-backup", str(b), *args], cwd=tmp_path,
                              text=True, capture_output=True, timeout=90,
                              env={"PATH": f"{bin_}:{os.environ['PATH']}", "HOME": str(tmp_path),
                                   "NEO_ETC": str(etc), "NEO_RESTORE_ALLOW_NONROOT": "1"})
    run.etc, run.data, run.b, run.tmp, run.home = etc, data, b, tmp_path, home
    return run


def _tree(*roots):
    return {str(p): (p.lstat().st_mode, 0 if p.is_dir() else p.lstat().st_mtime_ns, os.readlink(p) if p.is_symlink() else
                     p.read_bytes() if p.is_file() else b"")
            for r in roots for p in (r, *r.rglob("*"))}


def _unchanged(box, *args, why):
    before = _tree(box.data.parent, box.etc, box.b)
    r = box(*args)
    assert r.returncode == 1, r.stdout + r.stderr
    assert why in r.stderr and "Nothing was changed" in r.stderr
    assert _tree(box.data.parent, box.etc, box.b) == before
    return r


def test_without_apply_it_only_shows_the_plan(box):
    before = _tree(box.data.parent, box.etc, box.b)
    r = box()
    assert r.returncode == 0, r.stderr
    assert str(box.data) in r.stdout and "Nothing was changed" in r.stdout and "--apply" in r.stdout
    assert _tree(box.data.parent, box.etc, box.b) == before


def test_apply_puts_the_copy_back_and_keeps_what_was_there(box):
    backup = _tree(box.b)
    r = box("--apply")
    assert r.returncode == 0, r.stdout + r.stderr
    assert _word(box.data / "state.db") == "backup"
    assert (box.data / "credentials/k").read_text() == "backup"
    assert stat.S_IMODE((box.data / "credentials/k").stat().st_mode) == 0o600
    assert (box.data / "www/index.html").read_text() == "installed", "the pages fit the installed release"
    assert not (box.data / "update-request.json").exists(), "an old update request must not run again"
    aside, = box.data.parent.glob("neo.before-restore-*")
    assert _word(aside / "state.db") == "installed" and str(aside) in r.stdout
    assert not list(box.tmp.rglob("*.restoring-*"))
    assert _tree(box.b) == backup, "the backup is only read"


def test_settings_come_back_but_the_server_stays_itself(box):
    r = box("--apply")
    assert r.returncode == 0, r.stderr
    env = (box.etc / "neo.env").read_text()
    assert f"VULCAN_SESSION_SECRET={SECRET}" in env and "new-one" not in env
    assert "NEO_MAX_UPLOAD_MB=77" in env
    assert f"NEO_HOME={box.home}" in env and "/somewhere/else" not in env
    assert "https://here.example" in env and "old.example" not in env
    assert "LD_PRELOAD" not in env and "LD_PRELOAD" in r.stdout
    assert stat.S_IMODE((box.etc / "neo.env").stat().st_mode) == 0o640
    assert (box.etc / "publisher.pub").read_text() == "installed key"
    assert (box.etc / "extra.conf").read_text() == "mine"
    assert SECRET not in r.stdout + r.stderr


def test_mail_that_was_due_before_the_restore_does_not_go_out_again(box):
    r = box("--apply")
    assert r.returncode == 0, r.stderr
    c = sqlite3.connect(box.data / "state.db")
    assert dict(c.execute("SELECT draft_id, status FROM scheduled_draft_sends")) == {
        "late": "canceled", "later": "pending"}
    c.close()
    assert "1 waiting messages were held back" in r.stdout


def test_it_refuses_while_neo_runs(box):
    (box.tmp / "active").write_text("neo-web.service loaded active running Neo\n")
    r = _unchanged(box, "--apply", why="Neo is running: neo-web.service")
    assert "systemctl stop" in r.stderr


def test_it_refuses_when_neo_starts_during_the_copying(box, monkeypatch):
    _, RB, t = _module(box, monkeypatch)
    before = _tree(box.data, box.etc)
    answers = iter([[], ["neo-web.service"]])
    assert RB.main([str(box.b), "--apply"], units_active=lambda: next(answers)) == 1
    assert _tree(box.data, box.etc) == before
    assert not list(box.tmp.rglob("*.restoring-*"))


def test_a_failed_upgrade_puts_everything_back(box, monkeypatch, capsys):
    _, RB, t = _module(box, monkeypatch)
    before = _tree(box.data, box.etc)

    def broken(_t):
        assert _word(box.data / "state.db") == "backup"
        raise RB.RestoreError("schema upgrade failed")
    assert RB.main([str(box.b), "--apply"], units_active=list, migrate=broken) == 1
    assert "Nothing was changed" in capsys.readouterr().err
    assert _tree(box.data, box.etc) == before
    assert not list(box.tmp.rglob("*before-restore*"))


@pytest.mark.parametrize("bad,why", [
    ("open", "others can open"), ("no-db", "no usable data/state.db"), ("link-db", "no usable data/state.db"),
    ("no-env", "no usable etc/neo.env"), ("no-data", "no data folder"), ("newer", "Update Neo first"),
    ("other-place", "Install Neo with the same folders"), ("data-link", "is a link"),
    ("web-link", "the backup has a link")])
def test_it_refuses_what_it_cannot_put_back_whole(box, bad, why):
    d = box.b / "data"
    if bad == "open":
        box.b.chmod(0o755)
    elif bad in ("no-db", "link-db"):
        (d / "state.db").unlink()
        if bad == "link-db":
            (d / "state.db").symlink_to(box.data / "state.db")
    elif bad == "no-env":
        (box.b / "etc/neo.env").unlink()
    elif bad == "no-data":
        d.rename(box.b / "dta")
    elif bad == "newer":
        (box.home / "MANIFEST.json").write_text('{"version": "2026.12.1.1"}')
        (d / "update-status.json").write_text('{"current_version": "2026.12.10.1"}')
    elif bad == "other-place":
        p = box.b / "etc/neo.env"
        p.write_text(p.read_text().replace(f"NEO_DATA={box.data}", "NEO_DATA=/srv/neo"))  # install-path-ok: a foreign folder name
    elif bad == "data-link":
        box.data.rename(box.tmp / "real")
        box.data.symlink_to(box.tmp / "real")
    elif bad == "web-link":
        env = (box.etc / "neo.env").read_text()
        (box.etc / "neo.env").write_text(env + f"NEO_WEB_ROOT={box.data}/pub/www\n")
        (box.data / "pub/www").mkdir(parents=True)
        (box.tmp / "elsewhere").mkdir()
        (d / "pub").symlink_to(box.tmp / "elsewhere")
    _unchanged(box, "--apply", why=why)


def _module(box, monkeypatch):
    import neo_restore as NR
    import restore_backup as RB
    for k in list(os.environ):
        if k.startswith("NEO_"):
            monkeypatch.delenv(k)
    monkeypatch.setenv("NEO_ETC", str(box.etc))
    monkeypatch.setenv("NEO_RESTORE_ALLOW_NONROOT", "1")
    monkeypatch.setattr(RB, "STATE_ROOT", box.data.parent)
    return NR, RB, NR.Target.resolve()


def test_what_the_apps_saved_comes_back_too(box, monkeypatch):
    _, RB, _t = _module(box, monkeypatch)
    for d, w in ((box.b / "private-apps/neo-app-notes", "backup"), (box.data.parent / "private/neo-app-notes", "now"),
                 (box.b / "apps/neo-app-list", "backup"), (box.b / "apps/neo-app-x.before-restore-1", "no")):
        d.mkdir(parents=True)
        (d / "f").write_text(w)
    assert RB.main([str(box.b), "--apply"], units_active=list, migrate=lambda t: []) == 0
    root = box.data.parent
    assert (root / "private/neo-app-notes/f").read_text() == "backup"
    assert (root / "neo-app-list/f").read_text() == "backup"
    assert not (root / "neo-app-x.before-restore-1").exists()
    old, = (root / "private").glob("neo-app-notes.before-restore-*")
    assert (old / "f").read_text() == "now"


@pytest.mark.parametrize("same", [True, False])
def test_files_go_to_this_servers_service_user(box, monkeypatch, same):
    NR, RB, t = _module(box, monkeypatch)
    me = os.getuid()
    theirs = (me, 7) if same else (me + 1, 7)
    given = []
    monkeypatch.setattr(RB.os, "geteuid", lambda: 0)
    monkeypatch.setattr(NR, "_owner_uid", lambda user: theirs)
    monkeypatch.setattr(RB.os, "chown", lambda p, u, g, follow_symlinks: given.append((str(p), u, g, follow_symlinks)))
    (box.b / "data/link").symlink_to("/etc/hostname")
    RB._hand_over(box.b / "data", t)
    if same:
        assert not given, "ids that are right already are left alone"
    else:
        assert {g[1:] for g in given} == {(me + 1, 7, False)}
        assert {str(box.b / "data/state.db"), str(box.b / "data/link")} <= {g[0] for g in given}


def test_the_older_restore_names_this_command_for_a_folder(box):
    r = subprocess.run([sys.executable, "-I", str(REPO / "neo/install/neo_restore.py"), str(box.b)],
                       capture_output=True, text=True, timeout=60)
    assert r.returncode == 2 and "neo-setup restore-backup" in r.stderr
