"""A link planted in the credentials folder must not hand an app a root-only file.

systemd reads ``LoadCredential=`` as root and follows links; that folder belongs
to Neo's account. Measured with systemd 255: a link in place of the file, or of
its folder, was read. Now a small unit reads it as that account instead.
"""
from __future__ import annotations

import os
import stat
import subprocess
import types
from pathlib import Path

import pytest

from neo.domain import app_cred_unit as acu
from neo.install import neo_update as nu

UNIT = "neo-app-tracker.service"
OLD = ("[Unit]\nDescription=Echo service app tracker\nAfter=neo-app-tracker-egress.service\n"
       "Requires=neo-app-tracker-egress.service\n\n[Service]\nUser=neo-app-tracker\n"
       "LoadCredential=app:{path}\nEnvironment=ECHO_APP_SECRETS=%d/app\n\n[Install]\n"
       "WantedBy=multi-user.target\n")
NEO = 959


@pytest.fixture()
def as_root(monkeypatch):
    """Root's view of a server: {path: (uid, mode, link target or None)}."""
    def use(tree):
        def lstat(p):
            try:
                uid, mode, _ = tree[str(p)]
            except KeyError:
                raise FileNotFoundError(p) from None
            return types.SimpleNamespace(st_uid=uid, st_gid=uid, st_mode=mode)
        monkeypatch.setattr(acu, "os", types.SimpleNamespace(
            geteuid=lambda: 0, lstat=lstat, readlink=lambda p: tree[str(p)][2]))
        monkeypatch.setattr(acu.pwd, "getpwuid",
                            lambda uid: types.SimpleNamespace(pw_gid=uid + 1000))
    return use


D, F, L = stat.S_IFDIR | 0o755, stat.S_IFREG | 0o600, stat.S_IFLNK | 0o777


def test_the_copy_is_read_as_neo_and_kept_where_only_root_can_look():
    u = acu.copy_unit_text(UNIT, "/data/credentials/tracker.json", (959, 960))
    assert "User=root" in u and "RuntimeDirectoryMode=0700" in u and "UMask=0077" in u
    assert "RuntimeDirectory=neo-app-tracker-cred\n" in u
    run = [ln for ln in u.splitlines() if ln.startswith("ExecStart=")][0]
    assert "setpriv --reuid=959 --regid=960 --clear-groups --no-new-privs -- head " in run
    # an old copy never survives a failed read
    assert run.index("rm -f /run/neo-app-tracker-cred/app") < run.index("setpriv")
    # inactive again at once, or an automatic restart would load the old value
    assert "Type=oneshot" in u and "RemainAfterExit" not in u


def test_the_copy_step_works_in_a_real_shell(tmp_path):
    """The shell line itself, with this account in place of the change of account."""
    cred = tmp_path / "o'neil$HOME.json"
    cred.write_text("v1")
    out = tmp_path / "run"
    out.mkdir()
    u = acu.copy_unit_text(UNIT, str(cred), (1, 1))
    line = [ln for ln in u.splitlines() if ln.startswith("ExecStart=")][0]
    script = line[len("ExecStart=/bin/sh -c '"):-1].replace("$$", "$").replace(
        "/run/neo-app-tracker-cred", str(out))
    a, b = script.index("setpriv"), script.index("head -c")
    script = script[:a] + script[b:]

    def go():
        return subprocess.run(["/bin/sh", "-c", script], env={"PATH": "/usr/bin:/bin",
                              "CREDENTIAL": str(cred)}, capture_output=True).returncode
    assert go() == 0 and (out / "app").read_text() == "v1"
    cred.write_text("v2")
    assert go() == 0 and (out / "app").read_text() == "v2"
    cred.unlink()
    assert go() != 0 and not (out / "app").exists()


@pytest.mark.parametrize("bad", ["rel.json", "/a b", "/a:b", "/a%h", '/a"b', "/a\\b", "/a\nb", "/a\n"])
def test_a_path_that_would_say_something_else_is_refused(bad):
    with pytest.raises(ValueError, match="credential path"):
        acu.copy_unit_text(UNIT, bad, (1, 1))


@pytest.mark.parametrize("name", ["neo-app-a-egress.service", "neo-web.service", "x"])
def test_only_an_app_has_one(name):
    with pytest.raises(ValueError):
        acu.unit_name(name)


def test_neo_itself_reads_as_itself():
    assert acu.reader("/any/thing") == (os.geteuid(), os.getegid())


BASE = {"/var": (0, D, None), "/var/lib": (0, D, None), "/var/lib/box": (NEO, D, None),
        "/keep": (0, D, None), "/keep/key": (0, F, None)}


@pytest.mark.parametrize("extra", [
    {"/var/lib/box/credentials": (NEO, D, None), "/var/lib/box/credentials/a": (NEO, F, None)},
    {"/var/lib/box/credentials": (NEO, D, None), "/var/lib/box/credentials/a": (NEO, L, "/keep/key")},
    {"/var/lib/box/credentials": (NEO, L, "/keep")},
    {"/var/lib/box/credentials": (0, D, None), "/var/lib/box/credentials/a": (0, F, None)},
    {},
])
def test_root_reads_as_whoever_can_change_the_way_there(as_root, extra):
    """Whatever is planted under Neo's folder, also something of root's."""
    as_root({**BASE, **extra})
    assert acu.reader("/var/lib/box/credentials/a") == (NEO, NEO + 1000)


BLAIR = 4242


@pytest.mark.parametrize("last", [(NEO, F, None), (NEO, L, "/keep/key"), (NEO, L, "/home/blair")])
def test_a_data_folder_inside_someone_elses_is_read_as_neo(as_root, last):
    as_root({"/home": (0, D, None), "/home/blair": (BLAIR, D, None),
             "/home/blair/neo": (NEO, D, None), "/home/blair/neo/a": last, **BASE})
    assert acu.reader("/home/blair/neo/a")[0] == NEO


def test_a_link_of_roots_own_is_followed_to_the_real_folder(as_root):
    as_root({"/var": (0, D, None), "/var/data": (0, L, "../mnt/neo"), "/mnt": (0, D, None),
             "/mnt/neo": (NEO, D, None), "/": (0, D, None)})
    assert acu.reader("/var/data/a")[0] == NEO


def test_roots_own_folders_are_read_as_root_unless_others_can_write_there(as_root):
    as_root({"/srv": (0, D, None), "/srv/a": (0, F, None)})
    assert acu.reader("/srv/a") == (0, 0)
    as_root({"/srv": (0, D | 0o020, None), "/srv/a": (0, F, None)})
    with pytest.raises(ValueError, match="others can write"):
        acu.reader("/srv/a")


def test_a_circle_of_links_ends(as_root):
    as_root({"/a": (0, L, "/a")})
    with pytest.raises(ValueError, match="too many links"):
        acu.reader("/a")


# ------------------------------------------------ units already installed --

def test_an_installed_unit_gets_the_copy_unit_and_nothing_else_changes(tmp_path):
    f = tmp_path / UNIT
    before = OLD.format(path="/data/credentials/tracker.json")
    f.write_text(before)
    os.utime(f, (1000, 1000))
    none = tmp_path / "neo-app-plain.service"
    none.write_text("[Unit]\n[Service]\n")
    other = tmp_path / "neo-app-tracker-egress.service"
    other.write_text(before)
    assert acu.upgrade(tmp_path) == [UNIT]
    assert f.stat().st_mtime == 1000            # app_leftovers goes by it
    now = f.read_text()
    assert "LoadCredential=app:/run/neo-app-tracker-cred/app\n" in now
    assert "/data/credentials" not in now
    # exactly the lines a fresh install writes, the rest as it was
    kept = [ln for ln in now.splitlines() if ln not in acu.app_unit_lines(UNIT)]
    assert kept == before.replace("/data/credentials/tracker.json",
                                  "/run/neo-app-tracker-cred/app").splitlines()
    assert set(acu.app_unit_lines(UNIT)) <= set(now.splitlines())
    copy = (tmp_path / "neo-app-tracker-cred.service").read_text()
    assert copy == acu.copy_unit_text(UNIT, "/data/credentials/tracker.json",
                                      (os.geteuid(), os.getegid()))
    assert none.read_text() == "[Unit]\n[Service]\n" and other.read_text() == before
    assert acu.upgrade(tmp_path) == []          # and only once


def test_one_unit_that_cannot_be_changed_does_not_stop_the_others(tmp_path, capsys):
    (tmp_path / "neo-app-aaa.service").write_text(OLD.format(path="/has space"))
    (tmp_path / UNIT).write_text(OLD.format(path="/data/b"))
    (tmp_path / "neo-app-link.service").symlink_to(tmp_path / UNIT)
    assert acu.upgrade(tmp_path) == [UNIT]
    assert "neo-app-aaa.service not changed" in capsys.readouterr().err
    assert "/has space" in (tmp_path / "neo-app-aaa.service").read_text()


def test_a_unit_neo_writes_at_the_same_moment_is_left_alone(tmp_path, monkeypatch):
    f = tmp_path / UNIT
    f.write_text(OLD.format(path="/data/b"))
    real = acu.reader

    def slow(path):
        f.write_text("new")
        return real(path)
    monkeypatch.setattr(acu, "reader", slow)
    assert acu.upgrade(tmp_path) == [] and f.read_text() == "new"
    assert not (tmp_path / "neo-app-tracker-cred.service").exists()


def test_the_updater_runs_it_as_root_from_the_signed_release(tmp_path, monkeypatch):
    units = tmp_path / "units"
    units.mkdir()
    (units / UNIT).write_text(OLD.format(path="/data/b"))
    vendor = tmp_path / "vendor"
    (vendor / "neo" / "domain").mkdir(parents=True)
    tool = vendor / "neo" / "domain" / "app_cred_unit.py"
    tool.write_text(Path(acu.__file__).read_text())
    ops = nu.SystemOps(types.SimpleNamespace(vendor=vendor, root=tmp_path / "opt"))
    did = []
    monkeypatch.setattr(ops, "systemctl", lambda *a: did.append(a))
    monkeypatch.setattr(nu, "SYSTEMD_DIR", units)
    run, stale = subprocess.run, ["no\n\nno\n"]
    monkeypatch.setattr(nu.subprocess, "run", lambda cmd, **k: types.SimpleNamespace(
        stdout=stale[0], stderr="", returncode=0) if cmd[0] == "systemctl" else run(cmd, **k))
    ops.secure_app_units()                      # not root: nothing
    assert did == [] and "/data/b" in (units / UNIT).read_text()
    monkeypatch.setattr(nu.os, "geteuid", lambda: 0)
    ops.secure_app_units()
    assert did == [("daemon-reload",)] and "/data/b" not in (units / UNIT).read_text()
    ops.secure_app_units()
    assert did == [("daemon-reload",)]          # nothing left to do
    stale[0] = "no\n\nyes\n"
    ops.secure_app_units()                      # a run before this one died before the reload
    assert did == [("daemon-reload",)] * 2
    tool.unlink()
    ops.secure_app_units()                      # an older release


def test_every_scheduled_updater_run_does_it(tmp_path, monkeypatch):
    for k, d in (("NEO_ROOT", "opt"), ("NEO_DATA", "var"), ("NEO_ETC", "etc")):
        (tmp_path / d).mkdir()
        monkeypatch.setenv(k, str(tmp_path / d))
    monkeypatch.delenv("NEO_FEED_URL", raising=False)
    seen = []
    monkeypatch.setattr(nu.SystemOps, "watch_requests", lambda self: None)
    monkeypatch.setattr(nu.SystemOps, "secure_app_units", lambda self: seen.append(1))
    nu.main(["--from-request"])
    assert seen == [1]


def test_a_private_network_app_is_left_alone(tmp_path):
    """It is off in this version: no run of the updater writes a unit for it."""
    from neo.domain import app_private_net as pnet
    assert acu.NET_LAUNCHER == pnet.IN_LAUNCHER
    f = tmp_path / UNIT
    old = (f"[Unit]\nDescription=x\n[Service]\nLoadCredential={acu.CRED_ID}:/x/creds/a.json\n"
           f"ExecStart=/usr/bin/python3 -I {pnet.IN_LAUNCHER}\n")
    f.write_text(old)
    assert acu.upgrade(tmp_path) == [] and f.read_text() == old
    assert [p.name for p in tmp_path.iterdir()] == [UNIT]


# ------------------------------------------------ the link, and a half-done restore --

def _with_link(tmp_path, mark="tracker"):
    creds, units = tmp_path / "creds", tmp_path / "units"
    (creds / "service-keys").mkdir(parents=True)
    units.mkdir()
    key = creds / "tracker.json"
    key.write_text("{}")
    if mark == "tracker":
        (creds / "service-keys/tracker").symlink_to(key)
    else:
        (creds / "service-keys" / mark).touch()
    return units, key, creds / "service-keys/tracker"


@pytest.mark.parametrize("mark", ["tracker", "tracker.taken"])
@pytest.mark.parametrize("split", [False, True])
def test_a_unit_that_names_the_key_itself_reads_the_link(tmp_path, mark, split):
    """Also when the key was taken away: then the link is gone and only the mark is there."""
    units, key, link = _with_link(tmp_path, mark)
    (units / UNIT).write_text(OLD.format(path=key))
    cred = units / acu.unit_name(UNIT)
    if split:
        link.parent.rename(tmp_path / "aside")
        assert acu.upgrade(units) == [UNIT] and acu.key_path(cred.read_text()) == str(key)
        (tmp_path / "aside").rename(link.parent)
    assert acu.upgrade(units) == [UNIT] and acu.key_path(cred.read_text()) == str(link)
    assert acu.upgrade(units) == []


def test_an_app_does_not_start_while_a_restore_is_half_done(tmp_path):
    f, note = tmp_path / UNIT, "/invented/restore-not-finished.json"
    f.write_text("[Unit]\nDescription=x\n\n[Service]\nUser=neo-app-tracker\n")
    os.utime(f, (1000, 1000))
    net = tmp_path / "neo-app-net.service"
    net.write_text(f"[Unit]\n[Service]\nExecStart=/usr/bin/python3 -I {acu.NET_LAUNCHER}\n")
    (tmp_path / "neo-app-link.service").symlink_to(f)
    odd = tmp_path / "neo-app-odd.service"
    odd.write_text("[Service]\n")
    was = net.read_text()
    assert acu.upgrade(tmp_path, None, note) == [UNIT]
    assert f.read_text().splitlines()[:2] == ["[Unit]", f"AssertPathExists=!{note}"]
    assert f.stat().st_mtime == 1000 and net.read_text() == was and odd.read_text() == "[Service]\n"
    assert acu.upgrade(tmp_path, None, note) == []


def test_only_the_named_app_is_changed(tmp_path):
    for n in ("aaa", "tracker"):
        (tmp_path / f"neo-app-{n}.service").write_text(OLD.format(path=f"/data/{n}.json"))
    assert acu.upgrade(tmp_path, only="tracker") == [UNIT]
    assert "/data/aaa.json" in (tmp_path / "neo-app-aaa.service").read_text()


@pytest.mark.parametrize("bad", ["/a b", "/a\nExecStart=/x", "rel"])
def test_a_note_path_that_would_say_something_else_is_refused(bad):
    with pytest.raises(ValueError):
        acu.gated("[Unit]\n", bad)


@pytest.mark.parametrize("folder", ["current", "checkout"])
def test_a_unit_neo_writes_itself_has_the_same_line(tmp_path, monkeypatch, folder):
    """A checkout has no restore, so nothing to wait for."""
    from neo.domain import app_service as svc
    wrote = {}
    monkeypatch.setattr(svc, "REPO", tmp_path / folder)
    monkeypatch.setattr(svc, "_sudo", lambda argv, stdin=None: wrote.update({Path(argv[1]).name: stdin})
                        or subprocess.CompletedProcess(argv, 0, "", ""))
    for n in (UNIT, "neo-app-tracker-egress.service"):
        svc._write_unit(n, "[Unit]\nDescription=x\n")
    line = f"AssertPathExists=!{nu.restore_note(tmp_path)}"
    assert (line in wrote[UNIT]) is (folder == "current")
    assert line not in wrote["neo-app-tracker-egress.service"]
