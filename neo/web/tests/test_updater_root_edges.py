"""Where the updater, the move from the old server and the web standby installer meet
things that Neo's own account can write. Nothing here runs as root or starts a unit:
root is a stand-in, and every setting is invented."""
from __future__ import annotations

import getpass
import io
import json
import os
import re
import shutil
import sqlite3
import subprocess
import sys
import threading
import time
import types
from pathlib import Path

import pytest

from neo.domain import app_cred_unit as acu
from neo.install import neo_update as U

REPO = Path(__file__).resolve().parents[3]
MOVE = (REPO / "neo/install/legacy_cutover_root.sh").read_text()
STANDBY = REPO / "tools/install_web_standby.sh"


@pytest.fixture
def layout(tmp_path):
    L = U.Layout(root=tmp_path / "prefix", data=tmp_path / "data", etc=tmp_path / "etc")
    for d in (L.root / "releases", L.data / "state", L.etc):
        d.mkdir(parents=True)
    L.state_db.parent.mkdir(parents=True, exist_ok=True)
    (L.etc / "neo.env").write_text("NEO_INVENTED=1\n")
    c = sqlite3.connect(L.state_db)
    c.executescript("create table org_kv(key text, value text); create table inflight_turns(id);"
                    "insert into org_kv values('share_usage_stats','true'); insert into inflight_turns values(1);")
    c.commit()
    c.close()
    return L


@pytest.fixture
def as_root(monkeypatch):
    """The updater thinks it is root. Every program it starts is written down and run
    as the test's own account."""
    real, seen = subprocess.run, []

    def run(cmd, **kw):
        seen.append((list(cmd), dict(kw)))
        for k in ("user", "group", "extra_groups"):
            kw.pop(k, None)
        if cmd[0] == "runuser":
            cmd = cmd[4:]
        return real(cmd, **kw)
    monkeypatch.setattr(U.os, "geteuid", lambda: 0)
    monkeypatch.setattr(U.subprocess, "run", run)
    return seen


# -- 1: root opens no database of Neo's ---------------------------------------------

def test_root_opens_none_of_neos_databases_itself(layout, as_root, monkeypatch):
    def never(*a, **kw):
        raise AssertionError("root opened a database")
    monkeypatch.setattr(U.sqlite3, "connect", never)
    ops = U.SystemOps(layout, getpass.getuser())
    assert U.org_setting(layout, "share_usage_stats", False) is True
    assert ops.inflight_turns() == 1
    snap = U.snapshot_dbs(layout, "t")
    assert U.restore_snapshot(layout, snap) == [str(layout.state_db.relative_to(layout.data))]
    own = os.stat(layout.data)
    assert len(as_root) >= 4
    for cmd, kw in as_root:
        assert (kw["user"], kw["group"], kw["extra_groups"]) == (own.st_uid, own.st_gid, []), cmd[:3]


def test_a_snapshot_folder_that_became_a_link_is_not_read(layout):
    """An older updater kept its snapshots in the data folder."""
    kept = layout.data / "snapshots"
    kept.mkdir()
    snap = U.snapshot_dbs(layout, "t")
    away = layout.data / "elsewhere"
    shutil.move(snap, away)
    (kept / snap.name).symlink_to(away)
    before = layout.state_db.stat().st_ino
    with pytest.raises(U.UpdateError, match="is a link"):
        U.restore_snapshot(layout, kept / snap.name)
    assert layout.state_db.stat().st_ino == before


def test_the_feed_client_does_not_open_the_database_as_root(layout, as_root, monkeypatch):
    from neo.core import neo_feed_client as fc
    monkeypatch.setattr(fc, "share_usage_stats_enabled", lambda *a: pytest.fail("root opened the database"))
    monkeypatch.setattr(fc.FeedClient, "status", lambda self: {"enrolled": True})
    up = U.Updater(layout, U.SystemOps(layout, getpass.getuser()))
    monkeypatch.setattr(U.Layout, "vendor_release", lambda self: REPO)
    assert up._feed_client() is not None
    assert fc.share_usage_stats_enabled() is True


def _part(text, start, end):
    m = re.search(start + r".*?" + end, text, re.S | re.M)
    assert m, start
    return m.group(0)


def _bash(script, bin_, **env):
    return subprocess.run(["bash", "-c", "set -euo pipefail\n" + script], capture_output=True, text=True,
                          timeout=60, env={"PATH": f"{bin_}:/usr/local/bin:/usr/bin:/bin", **env})


def _exe(path, body):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("#!/bin/bash\n" + body + "\n")
    path.chmod(0o755)


def test_the_move_copies_each_database_as_the_old_account(tmp_path):
    old, snap, b = tmp_path / "old", tmp_path / "snap", tmp_path / "bin"
    (old / "bot").mkdir(parents=True)
    (snap / "db").mkdir(parents=True)
    c = sqlite3.connect(old / "bot/state.db")
    c.executescript("create table t(x); insert into t values(7);")
    c.close()
    _exe(b / "runuser", f'echo "$2 token=${{INVENTED_TOKEN-}}" >> {tmp_path}/ran; shift 3; AS_OLD=1 exec "$@"')
    # the stand-in for sqlite3 as root: env -i drops this folder from PATH for the old account
    _exe(b / "sqlite3", f"echo root >> {tmp_path}/ran; exec /usr/bin/sqlite3 \"$@\"")
    loop = _part(MOVE, r"^find \"\$OLD_ROOT\"[^\n]*\n(?=  rel=)", r"^done$")
    if "as_old()" in MOVE:
        loop = _part(MOVE, r"^as_old\(\) \{", r"^\}$") + "\n" + loop
    r = _bash('die() { echo "$*" >&2; exit 3; }; plain() { cat; }\n' + loop, b,
              OLD_ROOT=str(old), SNAP=str(snap), OLD_USER="oldneo", MODE="cutover", INVENTED_TOKEN="x")
    assert r.returncode == 0, r.stderr
    assert (tmp_path / "ran").read_text().startswith("oldneo ") and "root" not in (tmp_path / "ran").read_text()
    copy = snap / "db/bot_state.db.snapshot"
    assert sqlite3.connect(copy).execute("select x from t").fetchone() == (7,)
    assert sorted(p.name for p in (old / "bot").iterdir()) == ["state.db"]


@pytest.mark.parametrize("owner, uid, says", [("root", "0", "--old-user"), ("oldneo", "0", "ran as root"),
                                              ("gone", "", "no account gone"), ("oldneo", "1234", None)])
def test_the_move_needs_an_old_account_of_its_own(tmp_path, owner, uid, says):
    b = tmp_path / "bin"
    _exe(b / "id", f'[ $# = 1 ] && echo 0 && exit; [ -n "{uid}" ] || exit 1; echo {uid}')
    _exe(b / "stat", f"echo {owner}")
    head = _part(MOVE, r'^\[ "\$\(id -u\)" = 0 \]', r"(?=^OLD_HOME=)")
    r = _bash('die() { echo "$*" >&2; exit 3; }\n' + head + "\necho went on", b,
              OLD_ROOT=str(tmp_path), OLD_USER="", MODE="cutover")
    if says:
        assert r.returncode == 3 and says in r.stderr
    else:
        assert "went on" in r.stdout, r.stderr


def _preseed(tmp_path, old="oldneo"):
    """The preseed as it stands in the script. "runuser" writes down who would run what,
    and gives the old account a folder that only root could read as one it cannot."""
    data, b, ran = tmp_path / "data", tmp_path / "bin", tmp_path / "ran"
    data.mkdir()
    _exe(b / "runuser", f'''echo "$2 ${{*:4}}" >> {ran}; [ "$2" != {old} ] || chmod 000 {tmp_path}/roots
shift 3; "$@"; rc=$?; chmod 700 {tmp_path}/roots; exit $rc''')
    _exe(b / "install", ":")
    # the stand-in for rsync as root: env -i drops this folder from PATH for the two accounts
    _exe(b / "rsync", f'echo "root rsync" >> {ran}; exec /usr/bin/rsync "$@"')
    body = _part(MOVE, r'^if \[ "\$MODE" = preseed \]', r"^fi$")
    pre = "\n".join(['die() { echo "$*" >&2; exit 3; }', "quiet_neo() { :; }; step() { :; }",
                     _part(MOVE, r"^own_workspaces\(\) \{", r"^\}$") if "own_workspaces()" in MOVE else ""])
    r = _bash(pre + "\n" + body, b, MODE="preseed", NEO_PREFIX=str(tmp_path / "prefix"), NEO_DATA=str(data), NEO_USER=getpass.getuser(),
              OLD_USER=old, OLD_ROOT=str(tmp_path / "old"))
    return r, data / "workspaces", ran.read_text() if ran.exists() else ""


def test_the_preseed_is_read_and_written_as_the_two_accounts(tmp_path):
    src = tmp_path / "old/slack" "bot/workspaces"
    (tmp_path / "roots").mkdir()
    (src / "a b").mkdir(parents=True)
    (src / "a b/f g").write_text("x")
    (src / "big").write_bytes(os.urandom(3 << 20))      # more than a pipe holds, both ways
    (src / "tool").write_text("z")
    (src / "tool").chmod(0o6755)        # would run as Neo's account once that owns it
    for n in range(300):
        (src / f"n{n}").write_text("y")
    r, to, ran = _preseed(tmp_path)
    assert r.returncode == 0 and "PRESEED OK" in r.stdout and "WARN" not in r.stdout, r.stderr
    assert (to / "a b/f g").read_text() == "x"
    assert (to / "big").read_bytes() == (src / "big").read_bytes()
    assert len(list(to.iterdir())) == 303
    assert (to / "tool").stat().st_mode & 0o7777 == 0o755
    assert "root rsync" not in ran
    who = {line.split()[0] for line in ran.splitlines() if "rsync" in line}
    assert who == {"oldneo", getpass.getuser()}


def test_a_link_in_the_old_folder_does_not_carry_roots_files_over(tmp_path):
    (tmp_path / "roots").mkdir()
    (tmp_path / "roots/secret").write_text("root's")
    (tmp_path / "old/slack" "bot").mkdir(parents=True)
    (tmp_path / "old/slack" "bot/workspaces").symlink_to(tmp_path / "roots")
    r, to, ran = _preseed(tmp_path)
    assert "root rsync" not in ran
    assert not (to / "secret").exists()


# -- 2: a key is never read as a third account ----------------------------------------

@pytest.mark.parametrize("owner, taken", [(959, True), (0, True), (1234, False)])
def test_a_credential_owned_by_a_third_account_is_refused(tmp_path, monkeypatch, capsys, owner, taken):
    f = tmp_path / "neo-app-tracker.service"
    old = (f"[Unit]\nDescription=x\n\n[Service]\nUser=neo-app-tracker\n"
           f"LoadCredential=app:{tmp_path}/tracker.json\n")
    f.write_text(old)
    monkeypatch.setattr(acu, "reader", lambda p: (owner, owner))
    monkeypatch.setattr(acu.pwd, "getpwnam", lambda n: types.SimpleNamespace(pw_uid=959))
    monkeypatch.setattr(acu, "_write", lambda dest, body, like=None: dest.write_text(body))
    monkeypatch.setattr(acu.os, "geteuid", lambda: 0)
    assert bool(acu.upgrade(tmp_path, "neo")) is taken
    assert (f.read_text() == old) is (not taken)
    if not taken:
        assert "belongs to account 1234" in capsys.readouterr().err
        assert [p.name for p in tmp_path.iterdir()] == [f.name]


def test_the_updater_names_neos_account_to_the_unit_upgrade(layout, as_root, tmp_path, monkeypatch):
    sysd = tmp_path / "units"
    sysd.mkdir()
    monkeypatch.setattr(U, "SYSTEMD_DIR", sysd)
    monkeypatch.setattr(U.Layout, "vendor", property(lambda s: REPO))
    monkeypatch.setattr(U.subprocess, "run", lambda cmd, **kw: (as_root.append((cmd, kw)), types.SimpleNamespace(
        returncode=0, stdout="", stderr=""))[1])
    U.SystemOps(layout, "invented").secure_app_units()
    assert as_root[0][0][-3:] == [str(sysd), "invented", str(U.restore_note(layout.root))]


# -- 4: root's own settings stay with root ---------------------------------------------

def test_programs_run_as_neo_get_none_of_roots_settings(layout, as_root, monkeypatch, tmp_path):
    monkeypatch.setenv("INVENTED_ROOT_TOKEN", "x")
    me = getpass.getuser()
    ops = U.SystemOps(layout, me)
    rel = layout.root / "releases/9"
    rel.mkdir()
    (rel / "m.py").write_text(f"import json,os; open({str(tmp_path / 'env')!r},'w').write(json.dumps(dict(os.environ)))")
    assert ops.run_migrations(rel, {"migrations": ["m.py"]}) == ["m.py"]
    got = json.loads((tmp_path / "env").read_text())
    assert "INVENTED_ROOT_TOKEN" not in got and got["NEO_INVENTED"] == "1" and got["USER"] == me
    r = ops.as_service_user(["/usr/bin/env"], timeout=30, capture_output=True, text=True)
    assert "INVENTED_ROOT_TOKEN" not in r.stdout and "NEO_INVENTED=1" in r.stdout
    U.snapshot_dbs(layout, "t")
    assert all("INVENTED_ROOT_TOKEN" not in kw["env"] for _, kw in as_root)


# -- 5: Neo's account cannot hold up an update -----------------------------------------

@pytest.mark.parametrize("started", [time.time() + 9e6, float("inf"), 1e300, "9999-12-31T23:59:59Z"])
def test_a_start_in_the_future_is_no_running_update(layout, started):
    layout.status_file.write_text(json.dumps({"progress": {"active": True, "started_at": started, "steps": []}}))
    assert U.Status(layout).install_active() is False


@pytest.mark.parametrize("text", ['{"a":' * 5000 + "1" + "}" * 5000, '{"a":' * 200 + "1" + "}" * 200, "[" * 200000], ids=["objects", "a few", "lists"])
def test_a_file_nested_without_end_stops_nothing(layout, text):
    layout.status_file.write_text(text)
    layout.request_file.write_text(text)
    assert U.read_request(layout.request_file) == {}
    U.Status(layout).write(state="idle")
    assert json.loads(layout.status_file.read_text())["state"] == "idle"


@pytest.mark.parametrize("field", [{"history": 5}, {"history": [1, "x"]}, {"progress": [1]},
                                   {"progress": {"active": True, "steps": 7}}])
def test_a_status_of_another_form_stops_no_update(layout, field):
    layout.status_file.write_text(json.dumps(field))
    st = U.Status(layout)
    st.begin_install(from_version="1", to_version="2")
    assert st.install_active()


def test_neo_cannot_hold_the_update_lock(layout):
    assert layout.lock_file.parent == layout.root
    (layout.data / "update.lock").mkdir()
    with U.Updater(layout, U.SystemOps(layout, getpass.getuser())).lock():
        pass


def test_a_folder_in_place_of_the_request_does_not_stop_the_scheduled_run(layout, monkeypatch, capsys):
    layout.request_file.mkdir()
    ran = _from_request(layout, monkeypatch)
    assert ran == [{"honour_settings": True}]
    assert "cannot be taken" in capsys.readouterr().err


def _from_request(layout, monkeypatch):
    ran = []
    monkeypatch.setattr(U.Updater, "run_feed_update",
                        lambda self, **kw: ran.append(kw) or {"ok": True})
    monkeypatch.setattr(U.Updater, "recover_interrupted", lambda self: {})
    for n in ("watch_requests", "secure_app_units", "stop_private_network_apps", "check_wide_unit_right"):
        monkeypatch.setattr(U.SystemOps, n, lambda self: None, raising=False)
    monkeypatch.setattr(U, "Layout", lambda: layout)
    monkeypatch.setattr(U, "plain_output", lambda: None)
    U.main(["--from-request"])
    return ran


# -- 6: an old app with a private network is stopped ------------------------------------

def test_an_old_private_network_app_is_stopped_and_kept(layout, tmp_path, monkeypatch, capsys):
    sysd = tmp_path / "units"
    sysd.mkdir()
    net = "ExecStart=/usr/bin/python3 /opt/neo-app/net_launcher.py\n"  # install-path-ok: inside the app's sandbox
    for name, text in {"neo-app-tracker.service": net, "neo-app-tracker-egress.service": "x",
                       "neo-app-tracker-netrelay.service": "x", "neo-app-plain.service": "x",
                       "neo-app-off.service": net, "neo-web.service": net}.items():
        (sysd / name).write_text(text)
    calls = []

    def run(cmd, **kw):
        calls.append(cmd)
        off = "neo-app-off" in cmd[-1]
        return types.SimpleNamespace(returncode=0, stderr="", stdout="ActiveState=%s\nUnitFileState=%s\n" % (
            ("inactive", "disabled") if off else ("active", "enabled")))
    monkeypatch.setattr(U, "SYSTEMD_DIR", sysd)
    monkeypatch.setattr(U.subprocess, "run", run)
    ops = U.SystemOps(layout, "neo")
    ops.systemctl = lambda *a, **kw: calls.append(["systemctl", *a])
    ops.stop_private_network_apps()
    assert calls == []                                  # not root: nothing
    monkeypatch.setattr(U.os, "geteuid", lambda: 0)
    ops.stop_private_network_apps()
    assert [c for c in calls if "disable" in c] == [[
        "systemctl", "disable", "--now", "neo-app-tracker.service", "neo-app-tracker-netrelay.service",
        "neo-app-tracker-egress.service"]]
    assert "tracker was stopped and switched off" in capsys.readouterr().err
    assert len(list(sysd.iterdir())) == 6


# -- 19: the web standby installer runs signed code only ---------------------------------

@pytest.fixture
def standby(tmp_path):
    """Its first part, with `root` as the owner of everything but what OWNED names."""
    b = tmp_path / "bin"
    _exe(b / "id", "echo 0")
    _exe(b / "stat", 'case "$3" in $OWNED) echo 959 ;; *) echo 0 ;; esac')
    _exe(b / "find", 'a=(); for x in "$@"; do case "$x" in /022) a+=(/002) ;; *) a+=("$x") ;; esac; done\n'
         '[ "$1" != -H ] && case "$1" in /tmp|/dev/shm|/var/tmp) exit 0 ;; esac\n'
         f'exec /usr/bin/find "${{a[@]//#0/#{os.getuid()}}}"')
    head = STANDBY.read_text().split("UPSTREAM_CONF=", 1)[0]

    def run(name, manifest='{"version": "1"}', layout_file="", owned="none", link=None):
        tree = tmp_path / "releases" / name
        (tree / "tools").mkdir(parents=True)
        (tree / "neo").mkdir()
        (tree / "MANIFEST.json").write_text(manifest)
        (tree / ".neo-layout").write_text(layout_file)
        s = tree / "tools/install_web_standby.sh"
        s.write_text(head.replace("! -user 0", f"! -user {os.getuid()}") + '\necho "went on $NEO_HOME"\n')
        at = tree
        if link:
            at = tmp_path / link
            at.symlink_to(tree)
        return tree, subprocess.run(["bash", str(at / "tools/install_web_standby.sh")], capture_output=True,
                                    text=True, timeout=60, env={"PATH": f"{b}:/usr/bin:/bin", "OWNED": owned})
    return run


def test_the_standby_installer_runs_from_a_signed_release(standby):
    tree, r = standby("2.0", layout_file="NEO_HOME=/opt/neo/current\n")   # install-path-ok: sample
    assert r.returncode == 0 and r.stdout == f"went on {tree}\n", r.stderr


@pytest.mark.parametrize("kw", [dict(name="2.0+local.3"), dict(name="2.0+local.3", link="current"),
                                dict(name="2.0", manifest='{"local": {}}'), dict(name="2.0", manifest="nonsense"),
                                dict(name="2.0", owned="*/releases")])
def test_the_standby_installer_refuses_a_tree_neo_can_change(standby, kw):
    _, r = standby(**kw)
    assert r.returncode == 1 and "went on" not in r.stdout
    assert "refusing: " in r.stderr and "vendor/tools/install_web_standby.sh" in r.stderr


def test_a_local_change_cannot_carry_the_standby_installer():
    from tools import neo_localmods as lm
    for start in ("tools/install_web_standby.sh", "tools/nginx/"):
        assert start in U.PROTECTED_STARTS and start in lm.RELEASE_ONLY


# -- 20: the old sudoers file ---------------------------------------------------------------

SHIPPED = r"""# neo-units: an invented heading
Cmnd_Alias NEO_UNIT_CONTROL = \
    /usr/bin/systemctl ^(start|stop|restart|reset-failed|enable|disable)( neo-[a-zA-Z0-9@._-]+)+$, \
    /usr/bin/systemctl ^enable --now( neo-[a-zA-Z0-9@._-]+)+$, \
    /usr/bin/tee ^/etc/systemd/system/neo-[a-zA-Z0-9@._-]+\.service$
neo ALL=(root) NOPASSWD: NEO_UNIT_CONTROL
"""


@pytest.fixture
def sudoers(tmp_path, monkeypatch):
    d = tmp_path / "sudoers.d"
    d.mkdir()
    monkeypatch.setattr(U, "SUDOERS_DIR", d, raising=False)
    return d


def _visudo(code=0):
    return lambda cmd, **kw: types.SimpleNamespace(returncode=code, stdout="", stderr="bad" if code else "")


def test_the_file_neo_shipped_is_moved_where_sudo_skips_it(sudoers):
    (sudoers / "neo-units").write_text(SHIPPED)
    said = U.retire_wide_unit_right("neo", _visudo())
    assert [p.name for p in sudoers.iterdir()] == [U.WIDE_ASIDE] and "." in U.WIDE_ASIDE
    assert (sudoers / U.WIDE_ASIDE).read_text() == SHIPPED and len(said) == 1
    assert U.retire_wide_unit_right("neo", _visudo()) == []


@pytest.mark.parametrize("text", [SHIPPED + "neo ALL=(root) NOPASSWD: /usr/bin/true\n",
                                  SHIPPED.replace("neo ALL", "other ALL"), SHIPPED.replace("(root)", "(ALL)")])
def test_a_changed_file_only_gets_a_warning_with_the_command(sudoers, text):
    (sudoers / "neo-units").write_text(text)
    said = U.retire_wide_unit_right("neo", _visudo())
    assert (sudoers / "neo-units").read_text() == text
    assert len(said) == 1 and said[0].startswith("WARNING") and f"sudo rm {sudoers}/neo-units" in said[0]


def test_it_stays_when_sudo_would_break_without_it(sudoers):
    (sudoers / "neo-units").write_text(SHIPPED)
    assert "put back" in U.retire_wide_unit_right("neo", _visudo(1))[0]
    assert [p.name for p in sudoers.iterdir()] == ["neo-units"]
    (sudoers / "more").write_text("bob ALL=(root) NEO_UNIT_CONTROL\n")
    assert "uses its NEO_UNIT_CONTROL" in U.retire_wide_unit_right("neo", _visudo())[0]
    assert (sudoers / "neo-units").read_text() == SHIPPED


def test_other_sudo_files_are_not_named(sudoers):
    (sudoers / "admins").write_text("%admin ALL=(ALL) ALL\n# systemd/system/neo-x\n")
    (sudoers / "neo-apps").write_text("neo ALL=(root) NOPASSWD: /usr/local/bin/invented\n")
    assert U.retire_wide_unit_right("neo", _visudo()) == []


# -- from the review: what Neo's account can leave in its folder ----------------------------

def _feed(layout, monkeypatch):
    from neo.core import neo_feed_client as fc
    monkeypatch.setattr(U.Layout, "vendor_release", lambda self: REPO)
    monkeypatch.setattr(fc, "share_usage_stats_enabled", lambda *a: False)
    monkeypatch.setattr(fc.FeedClient, "status", lambda self: {"enrolled": True})
    return fc, U.Updater(layout, U.SystemOps(layout, getpass.getuser()))._feed_client()


@pytest.mark.parametrize("how", ["link", "pipe", "huge"])
def test_the_feed_key_is_read_only_as_a_plain_small_file(layout, monkeypatch, how):
    from neo.core import neo_feed_proto as proto
    fc, client = _feed(layout, monkeypatch)
    kp = client.key_path
    kp.parent.mkdir(parents=True, exist_ok=True)
    k = proto.new_private_key()
    kp.write_bytes(proto.private_bytes(k))
    assert proto.public_b64(client._key()) == proto.public_b64(k)
    away = layout.root / "roots"
    shutil.move(kp, away)
    if how == "link":
        kp.symlink_to(away)
    elif how == "huge":
        kp.write_bytes(away.read_bytes() + b" " * (1 << 20))
    else:
        os.mkfifo(kp)
        t = threading.Thread(target=lambda: pytest.raises(fc.FeedClientError, client._key), daemon=True)
        t.start()
        t.join(5)
        held = t.is_alive()
        if held:
            os.close(os.open(kp, os.O_WRONLY | os.O_NONBLOCK))
        assert not held
        return
    with pytest.raises(fc.FeedClientError):
        client._key()


def test_a_link_to_an_impossible_name_stops_nothing(layout, monkeypatch):
    long = "x" * 300
    (layout.data / "a.db").symlink_to(long)
    (layout.data / "voice").symlink_to(long)
    assert U.find_dbs(layout) == [layout.state_db]
    layout.request_file.symlink_to(long)
    ran = _from_request(layout, monkeypatch)
    assert ran == [{"honour_settings": True}]


@pytest.mark.parametrize("value", ["[" * 200000, "5", '{"a": 1}'])
def test_a_setting_of_another_form_is_the_default(layout, value):
    c = sqlite3.connect(layout.state_db)
    c.execute("insert into org_kv values('window', ?)", (value,))
    c.commit()
    c.close()
    assert U.org_setting(layout, "window", "02:00") == "02:00"


def test_a_file_that_is_no_database_is_named_and_left_out(layout):
    (layout.data / "junk.db").write_text("no database " * 500)
    skipped = []
    snap = U.snapshot_dbs(layout, "t", skipped)
    assert list(json.loads((snap / "index.json").read_text())) == [str(layout.state_db.relative_to(layout.data))]
    assert len(skipped) == 1 and "junk.db" in skipped[0]
    said = U.user_message({"ok": True, "version": "2.0.0", "not_backed_up": skipped})
    assert "junk.db" in said and "Neo is healthy" in said


def test_neos_main_database_is_never_left_out(layout):
    layout.state_db.write_text("no database " * 500)
    with pytest.raises(U.UpdateError, match="cannot back up"):
        U.snapshot_dbs(layout, "t", [])


def test_the_room_for_a_backup_counts_the_copy_and_not_the_holes(layout):
    layout.snapshots.mkdir(parents=True, exist_ok=True)
    real = os.stat(layout.state_db).st_size
    with open(layout.data / "holes.db", "wb") as f:
        f.truncate(1 << 40)
    ((folder, need),) = U.db_room(layout)
    assert folder == layout.snapshots and 2 * real <= need < 1 << 30


@pytest.mark.parametrize("bad", [5, ["x"], {"a": 1}])
def test_a_forged_version_in_the_status_is_dropped(layout, bad):
    st = U.Status(layout)
    st.write(state="updating")
    d = json.loads(layout.status_file.read_text())
    d["progress"] = {"to_version": bad, "steps": [], "active": True, "started_at": U.now_iso()}
    layout.status_file.write_text(json.dumps(d))
    st.state("migrating")
    st.state("switching")
    assert U.Status(layout).read()["state"] == "switching"


def test_a_page_without_end_does_not_hold_the_health_check(monkeypatch):
    class Slow:
        status = 200
        def __enter__(self): return self
        def __exit__(self, *a): return False
        def read(self, n=-1):
            time.sleep(4)
            return b"{}"
    monkeypatch.setattr(U.urllib.request, "urlopen", lambda *a, **k: Slow())
    t0 = time.monotonic()
    with pytest.raises(TimeoutError):
        U._ask("http://invented", 0.3)
    assert time.monotonic() - t0 < 3


def test_a_folder_in_place_of_the_migrations_list_is_moved_aside(layout, tmp_path):
    f = layout.data / "migrations-applied.json"
    (f / "kept").mkdir(parents=True)
    ops = U.SystemOps(layout, getpass.getuser())
    rel = tmp_path / "rel"
    rel.mkdir()
    (rel / "m.py").write_text("")
    assert ops.run_migrations(rel, {"migrations": ["m.py"]}) == ["m.py"]
    assert json.loads(f.read_text()) == ["m.py"]
    assert len(list(layout.data.glob("migrations-applied.json.*/kept"))) == 1


@pytest.mark.parametrize("url", ["file:///dev/zero", "ftp://invented/x"])
def test_the_feed_address_is_a_web_address(layout, monkeypatch, url):
    fc, client = _feed(layout, monkeypatch)
    monkeypatch.setattr(U.urllib.request, "urlopen", lambda *a, **k: pytest.fail("opened"))
    with pytest.raises(fc.FeedClientError, match="web address"):
        client._open(U.urllib.request.Request(url))


def test_a_feed_answer_without_end_is_dropped():
    class R:
        def read(self, n=-1):
            assert n > 0, "read without a limit"
            return b"x" * n
    with pytest.raises(OSError, match="too long"):
        U._bounded(R()).read()
    with pytest.raises(OSError, match="too long"):
        U._bounded(R(), cap=1 << 60, limit_s=0.05).read()
    short = io.BytesIO(b"{}")
    r = types.SimpleNamespace(read=short.read, read1=short.read1, length=98)
    with pytest.raises(OSError, match="stopped early"):
        U._bounded(r).read()
    assert len(U._bounded(R()).read(7)) == 7        # a package, piece by piece


def test_a_named_pipe_in_a_backup_is_refused(layout):
    snap = U.snapshot_dbs(layout, "t")
    ix = json.loads((snap / "index.json").read_text())
    (meta,) = ix.values()
    (snap / meta["file"]).unlink()
    os.mkfifo(snap / meta["file"])
    meta["size"] = 0
    (snap / "index.json").write_text(json.dumps(ix))
    done = []

    def go():
        try:
            U.restore_snapshot(layout, snap)
        except U.UpdateError as e:
            done.append(str(e))
    t = threading.Thread(target=go, daemon=True)
    t.start()
    t.join(5)
    assert done and "not a plain file" in done[0]


@pytest.mark.parametrize("sig", [15, 1])
def test_a_stop_ends_a_preseed_that_an_old_account_holds_up(tmp_path, sig):
    (tmp_path / "old/slack" "bot/workspaces").mkdir(parents=True)
    (tmp_path / "data").mkdir()
    b = tmp_path / "bin"
    _exe(b / "install", ":")
    _exe(b / "runuser", f'''[ "$2" = oldneo ] || {{ touch {tmp_path}/on; shift 3; exec "$@"; }}
exec sleep 30''')
    body = _part(MOVE, r'^if \[ "\$MODE" = preseed \]', r"^fi$")
    pre = "\n".join(["set -euo pipefail", 'die() { echo "$*" >&2; exit 3; }', "quiet_neo() { :; }; step() { :; }",
                     _part(MOVE, r"^own_workspaces\(\) \{", r"^\}$")])
    p = subprocess.Popen(["bash", "-c", pre + "\n" + body], stderr=subprocess.PIPE, text=True, env={
        "PATH": f"{b}:/usr/bin:/bin", "MODE": "preseed", "NEO_DATA": str(tmp_path / "data"),
        "NEO_PREFIX": str(tmp_path / "prefix"),
        "NEO_USER": getpass.getuser(), "OLD_USER": "oldneo", "OLD_ROOT": str(tmp_path / "old")})
    for _ in range(100):
        if (tmp_path / "on").exists():
            break
        time.sleep(0.05)
    time.sleep(0.3)
    p.send_signal(sig)
    try:
        _, said = p.communicate(timeout=10)
    finally:
        p.kill()
    assert p.returncode == 3 and "run the preseed again" in said


def test_a_backup_without_end_or_with_a_link_is_not_read(layout, tmp_path, monkeypatch):
    snap = U.snapshot_dbs(layout, "t")
    with pytest.raises(U.UpdateError, match="too long"):
        U.read_snapshot(snap, snap, time.monotonic() - 1)
    (meta,) = json.loads((snap / "index.json").read_text()).values()
    copy = snap / meta["file"]
    copy.rename(tmp_path / "same")
    copy.symlink_to(tmp_path / "same")      # what it holds is right; the place is not
    with pytest.raises(U.UpdateError, match="damaged"):
        U.read_snapshot(snap, snap, time.monotonic() + 60)
    (snap / "index.json").write_text('{"a":' * 30000 + "1" + "}" * 30000)
    with pytest.raises(U.UpdateError, match="damaged"):
        U.read_snapshot(snap, snap, time.monotonic() + 60)
