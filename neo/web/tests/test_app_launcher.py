"""The root-owned stored-app launcher: what it refuses, that its sandbox is the
same one app_runner builds, and what the app does without it. Nothing here is
root: the real mount, sudo and systemd path is tools/app_launcher_check.py."""
from __future__ import annotations

import dataclasses
import importlib.util
import json
import os
import pwd
import stat
import subprocess
import sys
import time
import types
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(REPO))

from neo.core import engines  # noqa: E402
from neo.domain import app_launch, app_runner  # noqa: E402

pytestmark = pytest.mark.usefixtures("settings_there")

RUN_ID = "demo_app-1700000000-0a1b2c3d"
PROXY = "127.88.3.4:40123"
ME = os.getuid()
SRC = "/run/neo-app-launcher/neo-apps-2/" + RUN_ID


def _load(name):
    spec = importlib.util.spec_from_file_location(name, REPO / "tools" / f"{name}.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


@pytest.fixture()
def L():
    return _load("app_launcher_root")


@pytest.fixture()
def I():
    return _load("app_launcher_install")


# --- the request --------------------------------------------------------------
def test_good_request(L):
    assert L.validate([RUN_ID, "600", PROXY]) == (RUN_ID, 600, "127.88.3.4", 40123)
    assert L.validate([RUN_ID, "1", "127.88.0.1:1024"])[1:] == (1, "127.88.0.1", 1024)
    assert L.validate([RUN_ID, "3600", "127.88.255.254:65535"])[1:] == (3600, "127.88.255.254", 65535)


BAD_IDS = [
    "", ".", "..", "/", "../" + RUN_ID, RUN_ID + "/..", "/etc", "a/" + RUN_ID, RUN_ID + "/",
    RUN_ID + "\n", "\n" + RUN_ID, RUN_ID + "\0", RUN_ID + " ", " " + RUN_ID, RUN_ID + ":x",
    RUN_ID + " -p User=root", "--uid=0", "-p", "%n" + RUN_ID, "$HOME", "Demo-1700000000-0a1b2c3d",
    "dem\u043e-1700000000-0a1b2c3d", "demo-\u0661\u0667\u0660\u0660\u0660\u0660\u0660\u0660\u0660\u0660-0a1b2c3d",
    "demo-170000000-0a1b2c3d", "demo-17000000000-0a1b2c3d", "demo-1700000000-0a1b2c3",
    "demo-1700000000-0a1b2c3d4", "demo-1700000000-0A1B2C3D", "demo-1700000000-0a1b2c3g",
    ".demo-1700000000-0a1b2c3d", "-demo-1700000000-0a1b2c3d", "..-1700000000-0a1b2c3d",
    "1demo-1700000000-0a1b2c3d", "d-1700000000-0a1b2c3d", "de.mo-1700000000-0a1b2c3d",
    "a" * 42 + "-1700000000-0a1b2c3d", "a" * 100000, "demo-1700000000", "demo_app",
]
BAD_LIMITS = [
    "", "0", "-1", "+5", "3601", "9999", "10000", "99999999999999999999", "1.5", "1e3", "0x10",
    "060", " 60", "60 ", "60\n", "60\0", "\u0666\u0660", "60s", "infinity", "60 User=root", "1_0",
]
BAD_PROXIES = [
    "", "127.0.0.1:8443", "127.88.3.4", "127.88.3.4:", ":40123", "localhost:40123",
    "127.88.3.4:80", "127.88.3.4:1023", "127.88.3.4:65536", "127.88.3.4:99999", "127.88.3.4:040123",
    "127.88.3.4:-1", "127.88.3.0:40123", "127.88.3.255:40123", "127.88.256.4:40123",
    "127.88.03.4:40123", "127.88.3.04:40123", "127.89.3.4:40123", "127.8.3.4:40123",
    "128.88.3.4:40123", "10.0.0.1:40123", "8.8.8.8:40123", "0.0.0.0:40123", "[::1]:40123",
    "127.88.3.4:40123\n", "127.88.3.4:40123\0", "\n127.88.3.4:40123", "127.88.3.4:40123/32 ::/0",
    "http://127.88.3.4:40123", "x@127.88.3.4:40123", "127.88.3.4:40123@evil",
    "127.88.3.\u0664:40123", "127x88.3.4:40123", "127.88x3.4:40123", "2136474372:40123",
]


@pytest.mark.parametrize("bad", BAD_IDS)
def test_refuses_bad_run_id(L, bad):
    with pytest.raises(L.Refused, match="bad run id"):
        L.validate([bad, "600", PROXY])


@pytest.mark.parametrize("bad", BAD_LIMITS)
def test_refuses_bad_limit(L, bad):
    with pytest.raises(L.Refused, match="bad time limit"):
        L.validate([RUN_ID, bad, PROXY])


@pytest.mark.parametrize("bad", BAD_PROXIES)
def test_refuses_bad_proxy(L, bad):
    with pytest.raises(L.Refused, match="bad proxy"):
        L.validate([RUN_ID, "600", bad])


@pytest.mark.parametrize("args", [
    [], [RUN_ID], [RUN_ID, "600"], [RUN_ID, "600", PROXY, ""],
    [RUN_ID, "600", PROXY, "playwright-python"],     # there is no kind argument
    [RUN_ID, "600", PROXY, "--uid=root"], ["-p", "User=root", RUN_ID, "600", PROXY]])
def test_refuses_wrong_argument_count(L, args):
    with pytest.raises(L.Refused, match="exactly 3"):
        L.validate(args)


def _exec(args, flags=("-IS",), env=None):
    return subprocess.run([sys.executable, *flags, str(REPO / "tools/app_launcher_root.py"), *args],
                          capture_output=True, text=True, stdin=subprocess.DEVNULL, env=env)


def test_process_refuses_with_78_and_one_line():
    r = _exec(["../x\nneo", "600", PROXY])
    assert r.returncode == 78 and r.stdout == ""
    assert r.stderr == "neo-app-launcher: refused: bad run id\n"
    assert app_launch.refusal(r.returncode, r.stderr) == "bad run id"


@pytest.mark.skipif(ME == 0, reason="needs a non-root user")
def test_process_refuses_when_not_root():
    r = _exec([RUN_ID, "600", PROXY])
    assert r.returncode == 78 and "not root" in r.stderr


def test_process_refuses_without_isolated_mode():
    r = _exec([RUN_ID, "600", PROXY], flags=())
    assert r.returncode == 78 and "python3 -IS" in r.stderr


def test_caller_environment_cannot_load_code(tmp_path):
    (tmp_path / "json.py").write_text("print('OWNED')")
    (tmp_path / "sitecustomize.py").write_text("print('OWNED')")
    r = _exec([RUN_ID, "0", PROXY], env={"PYTHONPATH": str(tmp_path), "PYTHONSTARTUP": "x",
                                         "PYTHONHOME": "", "PATH": str(tmp_path)})
    assert r.returncode == 78 and "OWNED" not in r.stdout + r.stderr


def test_launcher_is_stdlib_with_fixed_tools(L):
    src = (REPO / "tools/app_launcher_root.py").read_text()
    assert src.startswith("#!/usr/bin/python3 -IS\n")
    assert "shell=True" not in src and "import neo" not in src and "from neo" not in src
    for tool in (L.SYSTEMD_RUN, L.SYSTEMCTL, L.JOURNALCTL):
        assert tool.startswith("/usr/bin/")
    # The caller's environment is never read except to name the caller in the log.
    assert src.count("os.environ") == 1 and 'os.environ.get("SUDO_USER"' in src


def test_refusal_is_logged(L, monkeypatch):
    seen = []
    monkeypatch.setattr(L.syslog, "syslog", lambda lvl, t: seen.append(t))
    monkeypatch.setattr(L, "sys", types.SimpleNamespace(
        flags=types.SimpleNamespace(isolated=1, no_site=1)))
    assert L.main(["x\ny\u2028", "1", PROXY]) == 78
    assert len(seen) == 1 and "bad run id" in seen[0] and "\n" not in seen[0] and seen[0].isascii()


# --- the sandbox is the same one ------------------------------------------------
def _cfg(I, L, tmp="/var/lib/neo", without=(), **over):  # install-path-ok: compared, never opened
    conf = {"NEO_HOME": "/opt/neo/current", "NEO_DATA": tmp, "NEO_ENV_FILE": "/etc/neo/neo.env",  # install-path-ok: compared, never opened
            "NEO_USER": "neo", "NEO_PYTHON": "/opt/neo/current/.venv/bin/python",  # install-path-ok: compared, never opened
            "PLAYWRIGHT_BROWSERS_PATH": "/opt/neo/ms-playwright", **over}  # install-path-ok: compared, never opened
    return I.render_config(L, conf, without=without)


def _props(argv):
    return [argv[i + 1] for i, a in enumerate(argv) if a == "-p"]


@pytest.fixture()
def both(L, I, monkeypatch, tmp_path):
    """(app_runner's argv, the launcher's argv, config) for the same run."""
    data = "/var/lib/neo-parity-test"  # install-path-ok: a made-up data dir, never created
    home = "/opt/neo/current"  # install-path-ok: literal argv comparison
    for k in ("NEO_STATE_DB", "NEO_STORAGE_DB", "WORKSPACE_BASE", "NEO_JOBS_DIR"):
        monkeypatch.delenv(k, raising=False)
    monkeypatch.setenv("NEO_HOME", home)
    monkeypatch.setenv("NEO_DATA", data)
    monkeypatch.setenv("NEO_ENV_FILE", "/etc/neo/neo.env")  # install-path-ok: compared, never opened
    monkeypatch.setenv("NEO_CREDS_DIR", data + "/credentials")
    py = Path(home) / ".venv/bin/python"
    harness, browsers = Path(home) / "neo/domain/app_harness.py", Path("/opt/neo/ms-playwright")  # install-path-ok: compared, never opened
    for k, v in {"REPO": Path(home), "RUNS_ROOT": Path(data) / "app-runs", "PY_BIN": py,
                 "HARNESS": harness, "BROWSERS": browsers}.items():
        monkeypatch.setattr(app_runner, k, v)
    old = app_runner.unit_argv(
        run_dir=Path(data) / "app-runs" / RUN_ID, unit="U", proxy_url="http://" + PROXY,
        kind="playwright-python", timeout_s=600, user="neo-apps", py=py, harness=harness,
        browsers=browsers)
    cfg = _cfg(I, L, tmp=data)
    new = L.unit_argv(cfg, "neo-apps-2", RUN_ID, 600, "127.88.3.4", 40123, SRC)
    return old, new, cfg, data


def test_properties_match_app_runner(both):
    """Every property app_runner sets is set here, in the same order; the only
    differences are the ones named below, and none of them opens anything."""
    old, new, cfg, data = both
    run_dir = f"{data}/app-runs/{RUN_ID}"
    gone = set(_props(old)) - set(_props(new))
    added = set(_props(new)) - set(_props(old))
    under_mask = {p for p in _props(old) if p.startswith(f"InaccessiblePaths=-{data}/")}
    assert len(under_mask) >= 6
    assert gone == under_mask | {                        # hidden by the mask below
        "PrivateTmp=yes",                                # replaced by the two binds
        f"BindPaths={run_dir}",                          # same place, from the private disk
        "Environment=ECHO_APP_KIND=playwright-python"}   # the harness reads run.json
    assert added == {f"BindPaths={SRC}/run:{run_dir}", f"BindPaths={SRC}/tmp:/tmp",
                     f"BindPaths={SRC}/vartmp:/var/tmp", f"BindPaths={SRC}/shm:/dev/shm",
                     f"TemporaryFileSystem={data}", "UMask=0077", "TimeoutStopSec=10",
                     "LimitFSIZE=512M", "RemoveIPC=yes", "PrivateIPC=yes",
                     "RestrictNamespaces=yes",
                     "SystemCallFilter=~@keyring io_uring_setup io_uring_enter "
                     "io_uring_register"}
    common = [p for p in _props(old) if p not in gone]
    assert [p for p in _props(new) if p not in added] == common
    assert len(_props(new)) == len(set(_props(new)))


def test_command_line_matches_app_runner(both):
    old, new, _cfg_, _data = both
    strip = lambda a: [x for i, x in enumerate(a) if x != "-p" and (i == 0 or a[i - 1] != "-p")]  # noqa: E731
    o, n = strip(old), strip(new)
    assert o[0] == "systemd-run" and n[0] == "/usr/bin/systemd-run"
    assert n[1] == "--no-ask-password" and "--slice=system.slice" in n
    n = [x for x in n[2:] if x != "--slice=system.slice"]
    want = {"U": "neo-app-run-neo-apps-2", "Neo app run U": "Neo app run " + RUN_ID,
            "--uid=neo-apps": "--uid=neo-apps-2", "--gid=neo-apps": "--gid=neo-apps-2"}
    assert [want.get(x, x) for x in o[1:]] == n
    assert "--uid=neo-apps-2" in n and "--gid=neo-apps-2" in n and "--wait" in n and "--pipe" in n


def test_hardening_is_the_same_list(L):
    assert list(L.HARDENING) == [p for p in app_runner.HARDENING
                                 if not p.startswith("IPAddressAllow=") and p != "PrivateTmp=yes"]
    assert L.IN_APP == app_runner.IN_APP and L.OS_HOMES == app_runner._OS_HOMES
    assert L.SOCKET_HIDES == app_runner.SOCKET_HIDES and L.RESULT_MAX == app_launch.RESULT_MAX
    assert app_launch.OVERHEAD_S >= L.START_WAIT_S + 2 * 30 + L.WATCHDOG_EXTRA_S


# M4: these would carry a script's data past its proxy, or let it talk to root daemons.
@pytest.mark.parametrize("path", [
    "/run/systemd/resolve", "/run/nscd", "/run/dbus", "/run/snapd.socket",
    "/run/snapd-snap.socket", "/run/systemd/journal", "/run/user"])
def test_resolver_bus_and_snapd_sockets_are_hidden_on_both_paths(both, path):
    old, new, _c, _d = both
    assert f"InaccessiblePaths=-{path}" in _props(old)
    assert f"InaccessiblePaths=-{path}" in _props(new)


def test_each_extra_can_be_left_out_and_nothing_else(L, I, both):
    full = _props(both[1])
    for name, props in L.EXTRAS.items():
        cfg = _cfg(I, L, tmp=both[3], without=[name])
        less = _props(L.unit_argv(cfg, "neo-apps-2", RUN_ID, 600, "127.88.3.4", 40123, SRC))
        assert [p for p in full if p not in less] == [p.format(src=SRC) for p in props]
    with pytest.raises(L.Refused):
        _cfg(I, L, without=["NoNewPrivileges"])


def test_only_the_runs_own_proxy_is_reachable(both):
    allow = [p for p in _props(both[1]) if p.startswith("IPAddressAllow=")]
    assert allow == ["IPAddressAllow=127.88.3.4/32"]


def test_data_under_an_os_home_is_masked_once(L, I):
    argv = L.unit_argv(_cfg(I, L, tmp="/home/x/data"), "neo-apps-1", RUN_ID, 5, "127.88.1.1", 2000, "/run/m")
    assert [p for p in _props(argv) if p.startswith("Temporary")] == [
        "TemporaryFileSystem=/root", "TemporaryFileSystem=/home"]  # install-path-ok: compared, never opened


# --- config ---------------------------------------------------------------------
@pytest.mark.parametrize("path", [
    "", "relative/x", "/a b", "/a:b", "/a%h", "/a\n", "/a/../b", "/a/./b", "/a//b", "/a/", "/",
    "/a$b", "/a\\b", "/\u00e9", None, 5])
def test_config_refuses_odd_paths(L, I, path):
    for key in ("data", "venv", "python", "harness", "browsers"):
        with pytest.raises(L.Refused):
            L.check_config({**_cfg(I, L), key: path})
    with pytest.raises(L.Refused):
        L.check_config({**_cfg(I, L), "hide": [path]})


@pytest.mark.parametrize("over", [
    {"apps_users": ["root"]}, {"apps_users": ["a", "neo"]}, {"apps_users": ["a b"]},
    {"apps_users": ["a\n"]}, {"apps_users": []}, {"apps_users": ["a", "a"]},
    {"apps_users": "neo-apps"}, {"without": ["x"]}, {"without": "ipc"},
    {"service_user": "x:y"}, {"service_user": 5}, {"extra": 1}, {"hide": "x"}])
def test_config_refuses_odd_values(L, I, over):
    with pytest.raises(L.Refused):
        L.check_config({**_cfg(I, L), **over})


def test_config_missing_key(L, I):
    cfg = _cfg(I, L)
    cfg.pop("hide")
    with pytest.raises(L.Refused):
        L.check_config(cfg)


@pytest.mark.skipif(ME == 0, reason="needs a non-root user")
def test_config_and_code_must_be_root_only(L, I, tmp_path):
    p = tmp_path / "config.json"
    p.write_text(json.dumps(_cfg(I, L)))
    with pytest.raises(L.Refused):
        L.load_config(str(p))


def test_trusted_path_checks_every_step(L, tmp_path, monkeypatch):
    d = tmp_path.resolve() / "d"
    (d / "sub").mkdir(parents=True)
    f = d / "sub" / "f"
    f.write_text("x")
    (d / "link").symlink_to("sub")
    # Stand-in for "root": this test's own files are, unless marked bad.
    bad = set()
    monkeypatch.setattr(L, "root_only", lambda st: st.st_ino not in bad)
    if ME == 0:
        assert L.trusted_path(str(d / "link" / "f")) == str(f)
    else:
        with pytest.raises(L.Refused, match="untrusted link"):  # link owned by us, not root
            L.trusted_path(str(d / "link" / "f"))
    assert L.trusted_path(str(f)) == str(f)
    for step in (f, d / "sub", d):
        bad.add(step.stat().st_ino)
        with pytest.raises(L.Refused, match="not root-only"):
            L.trusted_path(str(f))
        bad.clear()
    with pytest.raises(L.Refused, match="missing"):
        L.trusted_path(str(d / "nope"))


def test_root_only(L):
    def st(uid, mode):
        return types.SimpleNamespace(st_uid=uid, st_mode=mode)
    assert L.root_only(st(0, 0o755)) and L.root_only(st(0, 0o700))
    for uid, mode in ((1, 0o755), (0, 0o775), (0, 0o757), (0, 0o1777)):
        assert not L.root_only(st(uid, mode))


def test_users_must_exist_and_not_be_root(L):
    for u in ("root", "no-such-user-xyz"):
        with pytest.raises(L.Refused):
            L.user_ids(u)


# --- the run directory ------------------------------------------------------------
@pytest.fixture()
def run(tmp_path, L, monkeypatch):
    monkeypatch.setattr(L, "root_only", lambda st: True)
    data = tmp_path.resolve() / "data"
    d = data / "app-runs" / RUN_ID
    (d / "scratch").mkdir(parents=True)
    (d / "files").mkdir()
    for n in ("script.py", "run.json", "identity.json"):
        (d / n).write_text("{}")
    os.chmod(d / "identity.json", 0o600)
    return types.SimpleNamespace(data=data, dir=d)


@pytest.fixture()
def disk(tmp_path, L, monkeypatch):
    """The run's private disk as a plain directory, and copies as ourselves."""
    root = tmp_path / "mounts"
    monkeypatch.setattr(L, "MOUNTS", str(root))
    monkeypatch.setattr(L, "mount_disk", lambda d: None)
    monkeypatch.setattr(L, "umount", lambda d: None)
    monkeypatch.setattr(L, "become", lambda u, g: None)
    root.mkdir(mode=0o700)
    d = L.Disk("u1", RUN_ID)
    d.run = Path(d.path) / "run"
    d.fd = os.open(d.run, L._DIR)
    yield d
    os.close(d.fd)


def _in(L, run, disk):
    return L.as_user(ME, os.getgid(), L.copy_in, str(run.dir), disk.fd)


def _out(L, run, disk):
    return L.as_user(ME, os.getgid(), L.copy_out, str(run.dir), disk.fd)


def test_inputs_and_results_are_copied_privately(L, run, disk):
    (run.dir / "files/a.txt").write_text("a")
    os.chmod(run.dir / "script.py", 0o6755)
    _in(L, run, disk)
    names = {str(p.relative_to(disk.run)): stat.S_IMODE(p.stat().st_mode)
             for p in disk.run.rglob("*")}
    assert names == {"script.py": 0o600, "run.json": 0o600, "identity.json": 0o600,
                     "scratch": 0o700, "files": 0o700, "files/a.txt": 0o600}
    (disk.run / "result.json").write_text("{}")
    (disk.run / "scratch/d/e").mkdir(parents=True)
    (disk.run / "scratch/d/e/f").write_text("deep")
    assert _out(L, run, disk) == ""
    assert (run.dir / "result.json").read_text() == "{}"
    assert (run.dir / "scratch/d/e/f").read_text() == "deep"
    for p in (run.dir / "scratch/d", run.dir / "scratch/d/e/f", run.dir / "result.json"):
        assert not p.stat().st_mode & 0o077 and p.stat().st_uid == ME
    import shutil                            # M5: nested files can be cleaned up
    shutil.rmtree(run.dir)
    assert not run.dir.exists()


@pytest.mark.parametrize("name", ["script.py", "run.json", "identity.json", "files/x"])
@pytest.mark.parametrize("how", ["symlink", "fifo", "dir"])
def test_copy_in_refuses_tricks(L, run, disk, tmp_path, name, how):
    victim = tmp_path / "victim"
    victim.write_text("x")
    p = run.dir / name
    p.unlink(missing_ok=True)
    {"symlink": lambda: p.symlink_to(victim), "fifo": lambda: os.mkfifo(p),
     "dir": lambda: p.mkdir()}[how]()
    t0 = time.monotonic()
    with pytest.raises(L.Refused, match="not a plain file"):
        _in(L, run, disk)
    assert time.monotonic() - t0 < 5


def test_copy_in_refuses_links_and_missing_files(L, run, disk, tmp_path):
    (run.dir / "files").rmdir()
    (run.dir / "files").symlink_to(tmp_path)
    with pytest.raises(L.Refused, match="files"):
        _in(L, run, disk)
    run.dir.rename(tmp_path / "real")
    with pytest.raises(L.Refused, match="run directory"):
        _in(L, run, disk)
    run.dir.symlink_to(tmp_path / "real")
    with pytest.raises(L.Refused, match="run directory"):
        _in(L, run, disk)


def test_copy_in_needs_script_and_run_json_only(L, run, disk):
    (run.dir / "identity.json").unlink()
    (run.dir / "files").rmdir()
    _in(L, run, disk)
    (run.dir / "run.json").unlink()
    (disk.run / "script.py").unlink()
    with pytest.raises(L.Refused, match="no run.json"):
        _in(L, run, disk)


def test_copy_out_leaves_links_and_big_results_behind(L, run, disk, tmp_path):
    secret = tmp_path / "secret"
    secret.write_text("s")
    (run.dir / "result.json").symlink_to(secret)   # planted on the way back in
    (disk.run / "scratch").mkdir()
    (disk.run / "scratch/link").symlink_to(secret)
    os.mkfifo(disk.run / "scratch/fifo")
    with open(disk.run / "result.json", "wb") as f:
        f.truncate(L.RESULT_MAX + 1)
    said = _out(L, run, disk)
    assert "result.json is over 4 MB" in said and "2 scratch entries" in said
    assert not (run.dir / "result.json").exists() and secret.read_text() == "s"
    assert os.listdir(run.dir / "scratch") == []
    with open(disk.run / "result.json", "wb") as f:
        f.truncate(L.RESULT_MAX)
    _out(L, run, disk)
    assert (run.dir / "result.json").stat().st_size == L.RESULT_MAX


def test_copy_out_is_bounded_and_keeps_the_screenshot(L, run, disk, monkeypatch):
    s = disk.run / "scratch"
    s.mkdir()
    for n in ("a", "b", "final.png"):
        (s / n).write_bytes(b"x" * 100)
    monkeypatch.setattr(L, "KEEP_BYTES", 150)
    assert "2 scratch entries" in _out(L, run, disk)
    assert os.listdir(run.dir / "scratch") == ["final.png"]
    monkeypatch.setattr(L, "KEEP_BYTES", 10 ** 6)
    monkeypatch.setattr(L, "KEEP_FILES", 1)
    (run.dir / "scratch/final.png").unlink()
    _out(L, run, disk)
    assert os.listdir(run.dir / "scratch") == ["final.png"]
    monkeypatch.setattr(L, "KEEP_FILES", 100)
    deep = s
    for _ in range(L.KEEP_DEPTH + 4):
        deep = deep / "d"
        deep.mkdir()
    _out(L, run, disk)
    assert 1 < len(list(run.dir.rglob("d"))) <= L.KEEP_DEPTH


def test_copy_out_keeps_only_the_result_on_a_nearly_full_disk(L, run, disk, monkeypatch):
    (disk.run / "scratch").mkdir()
    (disk.run / "scratch/a").write_text("x")
    (disk.run / "result.json").write_text("{}")
    monkeypatch.setattr(L, "KEEP_FREE", 1 << 62)
    assert "nearly full" in _out(L, run, disk)
    assert (run.dir / "result.json").exists() and not (run.dir / "scratch/a").exists()


def test_a_stuck_copy_is_killed(L, monkeypatch):
    monkeypatch.setattr(L, "become", lambda u, g: None)
    monkeypatch.setattr(L, "COPY_S", 0.3)
    t0 = time.monotonic()
    with pytest.raises(RuntimeError, match="too long"):
        L.as_user(ME, 1, time.sleep, 30)
    assert time.monotonic() - t0 < 5


def test_copies_give_up_root_first(L, monkeypatch):
    done = []
    for n in ("setgroups", "setresgid", "setresuid"):
        monkeypatch.setattr(L.os, n, lambda *a, n=n: done.append((n, a)))
    monkeypatch.setattr(L.os, "getresuid", lambda: (7, 7, 7))
    monkeypatch.setattr(L.os, "getresgid", lambda: (8, 8, 8))
    monkeypatch.setattr(L, "_libc", lambda: types.SimpleNamespace(prctl=lambda *a: 0))
    L.become(7, 8)
    assert done == [("setgroups", ([],)), ("setresgid", (8, 8, 8)), ("setresuid", (7, 7, 7))]
    monkeypatch.setattr(L.os, "getresuid", lambda: (7, 0, 7))
    with pytest.raises(OSError):
        L.become(7, 8)


@pytest.mark.skipif(ME == 0, reason="needs a non-root user")
def test_a_copy_that_cannot_give_up_root_copies_nothing(L, run, tmp_path):
    fd = os.open(tmp_path, L._DIR)
    before = os.listdir(tmp_path)
    with pytest.raises(RuntimeError):
        L.as_user(ME + 1, ME + 1, L.copy_in, str(run.dir), fd)
    os.close(fd)
    assert os.listdir(tmp_path) == before


def test_give_changes_owner_of_everything_but_links(L, disk, monkeypatch, tmp_path):
    (disk.run / "d").mkdir()
    (disk.run / "d/f").write_text("x")
    os.chmod(disk.run / "d/f", 0o6777)
    os.chmod(disk.run / "d", 0o777)
    (disk.run / "link").symlink_to(tmp_path)
    chowned = {}
    monkeypatch.setattr(L.os, "fchown",
                        lambda fd, u, g: chowned.__setitem__(os.fstat(fd).st_ino, (u, g)))
    disk.give(4242, 4343)
    top = Path(disk.path)
    want = [top / n for n in ("run", "tmp", "vartmp", "shm", "run/d", "run/d/f")]
    assert chowned == {p.stat().st_ino: (4242, 4343) for p in want}
    assert stat.S_IMODE((disk.run / "d/f").stat().st_mode) == 0o600
    assert stat.S_IMODE((disk.run / "d").stat().st_mode) == 0o700


def test_disk_is_a_limited_tmpfs(L, monkeypatch):
    seen = []
    monkeypatch.setattr(L, "_libc", lambda: types.SimpleNamespace(
        mount=lambda *a: seen.append(a) or 0))
    with pytest.raises(OSError, match="not mounted"):
        L.mount_disk("/usr/bin")
    _src, _dst, kind, flags, opts = seen[0]
    assert kind == b"tmpfs" and flags.value == L.MS_NOSUID | L.MS_NODEV
    assert opts == b"size=512m,nr_inodes=50000,mode=0700"


def test_mount_dirs_must_be_private(L, monkeypatch, tmp_path):
    monkeypatch.setattr(L, "MOUNTS", str(tmp_path / "m"))
    (tmp_path / "m").mkdir()
    os.chmod(tmp_path / "m", 0o755)
    with pytest.raises(L.Refused, match="untrusted mount"):
        L.take_user([("u1", 5, 5)])


# --- H2: one sandbox user per run --------------------------------------------------
@pytest.fixture()
def pool(L, monkeypatch, tmp_path):
    monkeypatch.setattr(L, "MOUNTS", str(tmp_path / "m"))
    alive = set()
    monkeypatch.setattr(L, "unit_alive", lambda u: u in alive)
    monkeypatch.setattr(L, "_systemctl", lambda *a: None)
    monkeypatch.setattr(L, "_ask", lambda a: "not-found\n")
    monkeypatch.setattr(L, "START_WAIT_S", 0.3)
    r, w = os.pipe()
    yield types.SimpleNamespace(alive=alive, line=r, w=w,
                                ids=[("u1", 11, 11), ("u2", 12, 12)])
    os.close(r)


def test_two_runs_never_share_a_user_and_a_third_is_told_busy(L, pool):
    a, b = L.take_user(pool.ids, pool.line), L.take_user(pool.ids, pool.line)
    assert (a[0], b[0]) == ("u1", "u2")
    with pytest.raises(L.Refused, match="busy: 2 app runs are already going"):
        L.take_user(pool.ids, pool.line)
    os.close(a[3])
    again = L.take_user(pool.ids, pool.line)
    assert again[0] == "u1"
    os.close(again[3]), os.close(b[3]), os.close(pool.w)


def test_a_user_with_a_live_process_is_not_handed_out(L, pool, monkeypatch):
    real = L.end_unit
    monkeypatch.setattr(L, "end_unit", lambda u, s: real(u, 0.1))
    pool.alive.add("neo-app-run-u1")               # its launcher was killed
    got = L.take_user(pool.ids, pool.line)
    assert got[0] == "u2"
    os.close(got[3])
    monkeypatch.setattr(L, "_ask", lambda a: "loaded\n")   # systemd still knows the unit
    monkeypatch.setattr(L, "forgotten", lambda u, f=L.forgotten: f(u, 0.1))
    with pytest.raises(L.Refused, match="busy"):
        L.take_user(pool.ids, pool.line)
    os.close(pool.w)


def test_waiting_stops_when_the_caller_goes(L, pool, monkeypatch):
    monkeypatch.setattr(L, "START_WAIT_S", 60)
    held = [L.take_user(pool.ids, pool.line) for _ in range(2)]
    os.close(pool.w)
    with pytest.raises(L.Cancelled):
        L.take_user(pool.ids, pool.line)
    for h in held:
        os.close(h[3])


def test_unit_alive_reads_the_kernels_answer(L, monkeypatch, tmp_path):
    monkeypatch.setattr(L, "CGROUPS", str(tmp_path))
    with pytest.raises(L.Refused, match="cgroup v2"):
        L.unit_alive("u")
    (tmp_path / "cgroup.controllers").write_text("")
    assert not L.unit_alive("u")
    d = tmp_path / "system.slice/u.service"
    d.mkdir(parents=True)
    for text, alive in (("populated 1\nfrozen 0\n", True), ("populated 0\nfrozen 0\n", False),
                        ("", True)):
        (d / "cgroup.events").write_text(text)
        assert L.unit_alive("u") is alive


def test_the_limits_of_a_run_are_the_reviewed_ones(L):
    """The other tests shrink these; this one holds their real values."""
    assert (L.DISK_MIB, L.DISK_FILES) == (512, 50000)
    assert (L.KEEP_BYTES, L.KEEP_FILES, L.KEEP_DEPTH) == (128 << 20, 2000, 16)
    assert (L.RESULT_MAX, L.KEEP_FREE) == (4 << 20, 5 << 30)
    assert (L.MAX_LIMIT_S, L.START_WAIT_S, L.COPY_S) == (3600, 30, 60)


def test_pool_users_must_be_separate_people(L, monkeypatch):
    who = {"neo": (5, 5), "u1": (11, 11), "u2": (12, 12)}
    groups = {}
    monkeypatch.setattr(L, "user_ids", lambda n: who[n])
    monkeypatch.setattr(L.os, "getgrouplist", lambda n, g: groups.get(n, [g]))
    monkeypatch.setattr(L.grp, "getgrnam", lambda n: types.SimpleNamespace(gr_gid=who[n][1]))
    cfg = {"service_user": "neo", "apps_users": ["u1", "u2"]}
    assert L.pool_ids(cfg) == [("u1", 11, 11), ("u2", 12, 12)]
    for bad in ((11, 12), (12, 11), (5, 12), (12, 5)):   # same uid, same gid, neo's
        who["u2"] = bad
        with pytest.raises(L.Refused, match="separate user"):
            L.pool_ids(cfg)
    who["u2"] = (12, 12)
    groups["u2"] = [12, 11]
    with pytest.raises(L.Refused, match="own group only"):
        L.pool_ids(cfg)
    groups.clear()
    # its main group is somebody else's: no group of its name, or another id
    for gid in (None, 99):
        def getgrnam(n, gid=gid):
            if gid is None:
                raise KeyError(n)
            return types.SimpleNamespace(gr_gid=gid)
        monkeypatch.setattr(L.grp, "getgrnam", getgrnam)
        with pytest.raises(L.Refused, match="own group only"):
            L.pool_ids(cfg)


@pytest.fixture()
def whole(L, I, run, disk, pool, monkeypatch):
    """launch() with everything but root, tmpfs and systemd."""
    cfg = _cfg(I, L, tmp=str(run.data))
    monkeypatch.setattr(L, "settle_process", lambda: None)
    monkeypatch.setattr(L, "join_host_mounts", lambda: None)
    monkeypatch.setattr(L, "load_config", lambda: cfg)
    monkeypatch.setattr(L, "user_ids", lambda n: (ME, os.getgid()))
    monkeypatch.setattr(L, "pool_ids", lambda c: [("u1", ME, os.getgid())])
    monkeypatch.setattr(L, "caller_gone", lambda *a: False)
    said = []
    monkeypatch.setattr(L, "say", said.append)
    pool.said = said
    return pool


def test_launch_runs_on_the_private_disk_and_cleans_up(L, run, whole, monkeypatch):
    def unit(argv, name, limit):
        src = next(p for p in _props(argv) if p.endswith(":" + str(run.dir)))
        src = Path(src.removeprefix("BindPaths=").split(":")[0])
        assert name == "neo-app-run-u1" and limit == 60 and (src / "script.py").exists()
        with pytest.raises(BlockingIOError):       # its user is locked while it runs
            lk = L._lock(L.MOUNTS + "/u1.lock")
            L.fcntl.flock(lk, L.fcntl.LOCK_EX | L.fcntl.LOCK_NB)
        (src / "result.json").write_text('{"ok": true}')
        given.append("ran")
        return 0
    monkeypatch.setattr(L, "supervise", unit)
    given = []
    real = L.Disk.give
    monkeypatch.setattr(L.Disk, "give", lambda d, *who: given.append(who) or real(d, *who))
    monkeypatch.setattr(L, "pool_ids", lambda c: [("u1", ME, 4343)])
    monkeypatch.setattr(L.os, "fchown", lambda *a: None)
    import shutil
    monkeypatch.setattr(L, "umount", lambda d: shutil.rmtree(d, ignore_errors=True))
    assert L.launch(RUN_ID, 60, "127.88.3.4", 40123) == 0 and not whole.said
    assert (run.dir / "result.json").read_text() == '{"ok": true}'
    # to the sandbox user, then back to the service user before it is read
    assert given == [(ME, 4343), "ran", (ME, os.getgid())]
    assert os.listdir(L.MOUNTS + "/u1") == []       # the disk is gone
    lk = L._lock(L.MOUNTS + "/u1.lock")             # and the user is free again
    L.fcntl.flock(lk, L.fcntl.LOCK_EX | L.fcntl.LOCK_NB)
    os.close(lk)


def test_nothing_is_copied_from_a_sandbox_that_will_not_die(L, run, whole, monkeypatch):
    def unit(argv, name, limit):
        whole.alive.add(name)
        return 124
    monkeypatch.setattr(L, "supervise", unit)
    real = L.end_unit
    monkeypatch.setattr(L, "end_unit", lambda u, s=0: real(u, 0.1))
    monkeypatch.setattr(L, "copy_out", lambda *a: pytest.fail("copied"))
    assert L.launch(RUN_ID, 60, "127.88.3.4", 40123) == 124
    assert "could not be stopped" in whole.said[0]


# --- running, stopping ----------------------------------------------------------------
@pytest.fixture()
def stops(L, monkeypatch):
    """systemctl stand-in: 'stop' ends the fake unit."""
    calls = []

    def fake(*args):
        calls.append(args)
        subprocess.run(["pkill", "-f", "fake-unit-" + str(os.getpid())])
    monkeypatch.setattr(L, "_systemctl", fake)
    L._signalled.clear()
    return calls


def _sh(code):
    return ["/bin/sh", "-c", code, f"fake-unit-{os.getpid()}"]


def test_exit_code_passes_through(L, stops):
    r, w = os.pipe()
    for code in (0, 1, 2, 77, 203, 255):
        assert L.supervise(_sh(f"exit {code}"), "u", 60, r) == code
    assert not stops
    os.close(r), os.close(w)


def test_over_the_limit_is_124(L, stops):
    r, w = os.pipe()
    assert L.supervise(_sh("sleep 1.2; exit 1"), "u", 1, r) == 124
    assert L.supervise(_sh("sleep 1.2; exit 0"), "u", 1, r) == 0
    os.close(r), os.close(w)


def test_closing_the_lifeline_stops_the_unit(L, stops):
    r, w = os.pipe()
    os.close(w)
    t0 = time.monotonic()
    assert L.supervise(_sh("sleep 60; :"), "neo-app-run-x", 60, r) == 143
    assert stops[0] == ("stop", "--no-block", "neo-app-run-x") and time.monotonic() - t0 < 10
    os.close(r)


def test_a_signal_stops_the_unit(L, stops):
    r, w = os.pipe()
    L._signalled.append(15)
    assert L.supervise(_sh("sleep 60; :"), "u", 60, r) == 143 and stops
    os.close(r), os.close(w)


def test_watchdog_stops_a_unit_that_outlives_its_limit(L, stops, monkeypatch):
    monkeypatch.setattr(L, "WATCHDOG_EXTRA_S", 0)
    r, w = os.pipe()
    assert L.supervise(_sh("sleep 60; :"), "u", 1, r) == 124 and stops
    os.close(r), os.close(w)


# --- installer --------------------------------------------------------------------------
def test_sudoers_is_one_exact_path(L, I):
    lines = [x for x in I.render_sudoers(L, "neo").splitlines() if not x.startswith("#")]
    assert lines == ["neo ALL=(root) NOPASSWD: /usr/local/lib/neo-app-launcher/neo_app_launcher"]
    assert str(app_launch.LAUNCHER) == L.BASE + "/neo_app_launcher"
    for bad in ("neo ALL", "%neo", "a,b", "neo\nx", "ALL", ""):
        with pytest.raises(I.Stop):
            I.render_sudoers(L, bad)


@pytest.mark.skipif(not os.access("/usr/sbin/visudo", os.X_OK), reason="no visudo")
def test_sudoers_passes_visudo(L, I, tmp_path):
    f = tmp_path / "s"
    f.write_text(I.render_sudoers(L, "neo"))
    r = subprocess.run(["/usr/sbin/visudo", "-c", "-f", str(f)], capture_output=True, text=True)
    assert "parsed OK" in r.stdout + r.stderr or "syntax error" not in r.stdout + r.stderr


def test_config_overrides(L, I):
    cfg = _cfg(I, L, NEO_STATE_DB="/srv/db/state.db", WORKSPACE_BASE="/srv/ws")
    assert "/srv/db/state.db" in cfg["hide"] and "/srv/ws" in cfg["hide"]
    assert "/var/lib/neo/state.db" not in cfg["hide"]  # install-path-ok: compared, never opened
    # never hides what every run needs
    assert "/opt/neo" not in _cfg(I, L, NEO_JOBS_DIR="/opt/neo")["hide"]  # install-path-ok: compared, never opened
    for over in ({"NEO_APP_RUNS": "/srv/runs"}, {"ECHO_APP_RUNS": "/srv/runs"}, {"NEO_DATA": ""},
                 {"NEO_HOME": ""}, {"PLAYWRIGHT_BROWSERS_PATH": ""}):
        with pytest.raises(I.Stop):
            _cfg(I, L, **over)
    with pytest.raises(L.Refused):
        _cfg(I, L, NEO_APP_RUN_USER="a b")


def test_only_known_settings_are_kept(I, tmp_path):
    f = tmp_path / "env"
    f.write_text("API_KEY=sekrit\n# NEO_USER=x\nexport NEO_USER='neo'\nNEO_STATE_DB=\"/a\"\n")
    assert I.read_keys(str(f)) == {"NEO_USER": "neo", "NEO_STATE_DB": "/a"}


@pytest.mark.skipif(ME == 0, reason="needs a non-root user")
def test_installer_checks_its_files_before_loading_them(I, monkeypatch, tmp_path, capsys):
    assert I.own_files_ok(os.path.realpath("/usr/bin/env"))
    mine = tmp_path / "app_launcher_root.py"
    mine.write_text("raise SystemExit('ran as root')")
    assert not I.own_files_ok(str(mine))
    # Root's file in a directory somebody else owns or can write.
    st = types.SimpleNamespace
    tree = {"/": st(st_uid=0, st_mode=0o40755), "/a": st(st_uid=0, st_mode=0o40755),
            "/a/f": st(st_uid=0, st_mode=0o100644)}
    with monkeypatch.context() as m:
        m.setattr(I.os, "lstat", lambda p: tree[p])
        m.setattr(I.os.path, "islink", lambda p: False)
        good = I.own_files_ok("/a/f")
        tree["/a"] = st(st_uid=0, st_mode=0o40775)
        group = I.own_files_ok("/a/f")
        tree["/a"] = st(st_uid=1000, st_mode=0o40755)
        other = I.own_files_ok("/a/f")
    assert (good, group, other) == (True, False, False)
    monkeypatch.setattr(I, "SOURCE", str(mine))
    monkeypatch.setattr(I.os, "geteuid", lambda: 0)
    monkeypatch.setattr(I, "load_launcher", lambda *a: pytest.fail("loaded before the check"))
    assert I.main(["--release", "/x"]) == 1
    assert "fresh root-only directory" in capsys.readouterr().err


def test_installer_runs_only_from_a_private_directory(I, monkeypatch, tmp_path):
    here = tmp_path / "d"
    here.mkdir(mode=0o700)
    seen = []
    monkeypatch.setattr(I, "own_files_ok", lambda p, o=0: seen.append(p) or True)
    assert I.private_copy_ok(str(here))
    assert seen == [f"{here}/app_launcher_install.py", f"{here}/app_launcher_root.py"]
    os.chmod(here, 0o755)
    assert not I.private_copy_ok(str(here))
    os.chmod(here, 0o700)
    monkeypatch.setattr(I, "own_files_ok", lambda p, o=0: not p.endswith("root.py"))
    assert not I.private_copy_ok(str(here))


@pytest.mark.parametrize("args", [[], ["--launcher-sha256", "0" * 64], ["--uninstall"]])
def test_installer_refuses_a_launcher_with_another_checksum(I, monkeypatch, capsys, args):
    monkeypatch.setattr(I.os, "geteuid", lambda: 0)
    monkeypatch.setattr(I, "private_copy_ok", lambda *a: True)
    monkeypatch.setattr(I, "load_launcher", lambda *a: pytest.fail("loaded before the check"))
    assert I.main(["--release", "/x", *args]) == 1
    assert "checksum" in capsys.readouterr().err


def test_installer_loads_the_bytes_it_checked(I, monkeypatch):
    """Swapping the file after the check changes nothing."""
    import hashlib
    mod = I.load_launcher(b"X = 1\n")
    assert mod.X == 1 and mod.__name__ != "__main__"
    src = (REPO / "tools/app_launcher_root.py").read_bytes()
    got = []
    monkeypatch.setattr(I.os, "geteuid", lambda: 0)
    monkeypatch.setattr(I, "private_copy_ok", lambda *a: True)
    monkeypatch.setattr(I, "gather", lambda *a: ({"NEO_HOME": "/h"}, ""))
    monkeypatch.setattr(I, "render_config", lambda *a: {
        "service_user": "neo", "apps_users": [], "python": "/p"})
    monkeypatch.setattr(I, "install", lambda L, c, s: got.append(s))
    assert I.main(["--release", "/x", "--launcher-sha256", hashlib.sha256(src).hexdigest()]) == 0
    assert got == [src]


def test_nothing_tells_anyone_to_run_it_from_the_release():
    """H1: root must never run a file a local change could have replaced."""
    for f in ("tools/app_launcher_install.py", "tools/app_launcher_root.py",
              "tools/app_launcher_check.py", "neo/domain/app_launch.py"):
        text = (REPO / f).read_text()
        for line in text.splitlines():
            assert not ("sudo python3" in line and "app_launcher_install" in line), (f, line)
        assert "/opt/neo/current" not in text, f  # install-path-ok: compared, never opened
    msg = app_launch.not_installed_error()
    assert "checked copy" in msg and "sudo" not in msg


def test_the_documented_command_checks_the_copies_it_runs(tmp_path):
    """The exact shell from the docstring, minus sudo, with this tree's files."""
    import hashlib
    import textwrap
    doc = (REPO / "tools/app_launcher_install.py").read_text().split('"""')[1]
    cmd = textwrap.dedent(doc[doc.index("    sudo sh -ec"):doc.index("The same line with")])
    cmd = cmd.replace("\\\\", "\\").replace("\\\\n", "\\n").replace("sudo ", "", 1)
    rel = tmp_path / "rel"
    (rel / "tools").mkdir(parents=True)
    names = ("app_launcher_install.py", "app_launcher_root.py")
    sums = []
    for n in names:
        body = f"import sys; print('ran', sys.argv[1:])  # {n}\n"
        (rel / "tools" / n).write_text(body)
        sums.append(hashlib.sha256(body.encode()).hexdigest())
    cmd = (cmd.replace("/root/", f"{tmp_path}/").replace("INSTALLER_SHA256", sums[0])  # install-path-ok: compared, never opened
           .replace("LAUNCHER_SHA256", sums[1]).replace("RELEASE", str(rel)))
    r = subprocess.run(["/bin/sh", "-c", cmd], capture_output=True, text=True)
    assert r.returncode == 0 and f"ran ['--release', '{rel}', '--launcher-sha256', '{sums[1]}']" in r.stdout, r
    for n in names:                                # either file changed: nothing runs
        old = (rel / "tools" / n).read_text()
        (rel / "tools" / n).write_text(old + "#")
        r = subprocess.run(["/bin/sh", "-c", cmd], capture_output=True, text=True)
        assert r.returncode != 0 and "ran" not in r.stdout
        (rel / "tools" / n).write_text(old)
    assert os.listdir(tmp_path) == ["rel"]         # its directory is cleaned up


def test_installer_refuses_non_root(I, capsys):
    assert I.main([]) == 2 and I.main(["--uninstall"]) == 2
    assert "checked copy" in capsys.readouterr().err


def _fake_root(L, I, monkeypatch, tmp_path, visudo):
    base = tmp_path / "lib"
    monkeypatch.setattr(L, "BASE", str(base))
    monkeypatch.setattr(L, "CONFIG", str(base / "config.json"))
    monkeypatch.setattr(L, "trusted_path", lambda p: p)
    monkeypatch.setattr(L, "user_ids", lambda u: (1, 1))
    monkeypatch.setattr(I, "SUDOERS", str(tmp_path / "neo-app-launcher"))
    monkeypatch.setattr(I, "visudo", visudo)
    monkeypatch.setattr(I.os, "chown", lambda *a: None)
    monkeypatch.setattr(I.os, "fchown", lambda *a: None)
    monkeypatch.setattr(L, "MOUNTS", str(tmp_path / "mounts"))
    monkeypatch.setattr(L, "SYSTEMCTL", "/bin/true")
    monkeypatch.setattr(L, "unit_alive", lambda u: False)
    monkeypatch.setattr(L, "pool_ids", lambda cfg: [])
    # A user database of our own, driven by the real commands.
    I.users = {}
    monkeypatch.setattr(I, "pwd", types.SimpleNamespace(
        getpwnam=lambda n: I.users[n], getpwall=lambda: list(I.users.values())))
    real = subprocess.run

    def fake(argv, **k):
        if argv[0] == I.USERADD:
            I.users[argv[-1]] = types.SimpleNamespace(
                pw_name=argv[-1], pw_gecos=argv[argv.index("--comment") + 1])
        elif argv[0] == I.USERDEL:
            del I.users[argv[-1]]
        else:
            return real(argv, **k)
        return subprocess.CompletedProcess(argv, 0)
    monkeypatch.setattr(I, "subprocess", types.SimpleNamespace(run=fake, DEVNULL=subprocess.DEVNULL))
    return base


GOOD = b"#!/bin/sh\nexit 78\n"


def test_install_twice_then_uninstall(L, I, monkeypatch, tmp_path):
    base = _fake_root(L, I, monkeypatch, tmp_path, lambda *a: True)
    for _ in range(2):
        I.install(L, _cfg(I, L), GOOD)
    assert sorted(p.name for p in base.iterdir()) == ["config.json", "neo_app_launcher"]
    assert stat.S_IMODE((base / "neo_app_launcher").stat().st_mode) == 0o755
    assert stat.S_IMODE((tmp_path / "neo-app-launcher").stat().st_mode) == 0o440
    assert sorted(I.users) == ["neo-apps-1", "neo-apps-2", "neo-apps-3"]
    other = types.SimpleNamespace(pw_name="neo-apps-9", pw_gecos="a person")
    old = types.SimpleNamespace(pw_name="neo-apps", pw_gecos=I.MARK)
    I.users.update({"neo-apps-9": other, "neo-apps": old})
    (tmp_path / "mounts/neo-apps-1/run").mkdir(parents=True)
    (tmp_path / "mounts/neo-apps-1.lock").write_text("")
    I.uninstall(L)
    I.uninstall(L)
    assert not base.exists() and not (tmp_path / "neo-app-launcher").exists()
    assert not (tmp_path / "mounts").exists()
    assert sorted(I.users) == ["neo-apps", "neo-apps-9"]    # only what it made


def test_install_never_takes_over_somebody_elses_user(L, I, monkeypatch, tmp_path):
    base = _fake_root(L, I, monkeypatch, tmp_path, lambda *a: True)
    I.users["neo-apps-2"] = types.SimpleNamespace(pw_name="neo-apps-2", pw_gecos="a person")
    with pytest.raises(I.Stop, match="already exists"):
        I.install(L, _cfg(I, L), GOOD)
    assert not (tmp_path / "neo-app-launcher").exists() and not (base / "config.json").exists()


def test_install_refuses_a_pool_that_shares_ids(L, I, monkeypatch, tmp_path):
    base = _fake_root(L, I, monkeypatch, tmp_path, lambda *a: True)

    def shared(cfg):
        raise L.Refused("each sandbox user must be a separate user, in its own group")
    monkeypatch.setattr(L, "pool_ids", shared)
    with pytest.raises(L.Refused):
        I.install(L, _cfg(I, L), GOOD)
    assert not (tmp_path / "neo-app-launcher").exists() and not (base / "config.json").exists()


def test_a_bad_new_launcher_replaces_nothing(L, I, monkeypatch, tmp_path):
    base = _fake_root(L, I, monkeypatch, tmp_path, lambda *a: True)
    I.install(L, _cfg(I, L), GOOD)
    with pytest.raises(I.Stop, match="nothing was changed"):
        I.install(L, _cfg(I, L), b"#!/bin/sh\nexit 0\n")
    assert (base / "neo_app_launcher").read_bytes() == GOOD
    assert (tmp_path / "neo-app-launcher").exists()


def test_uninstall_takes_the_right_away_even_if_a_script_will_not_stop(L, I, monkeypatch, tmp_path):
    base = _fake_root(L, I, monkeypatch, tmp_path, lambda *a: True)
    I.install(L, _cfg(I, L), GOOD)
    monkeypatch.setattr(L, "end_unit", lambda u: u != "neo-app-run-neo-apps-1")
    with pytest.raises(I.Stop, match="still running as neo-apps-1"):
        I.uninstall(L)
    assert not base.exists() and not (tmp_path / "neo-app-launcher").exists()
    assert "neo-apps-1" in I.users


def test_install_grants_nothing_when_a_check_fails(L, I, monkeypatch, tmp_path):
    grant = tmp_path / "neo-app-launcher"
    _fake_root(L, I, monkeypatch, tmp_path, lambda *a: False)      # already broken sudoers
    with pytest.raises(I.Stop):
        I.install(L, _cfg(I, L), GOOD)
    assert not grant.exists() and not (tmp_path / "lib").exists()
    monkeypatch.setattr(I, "visudo", lambda *a: not a)             # our line is bad
    with pytest.raises(I.Stop):
        I.install(L, _cfg(I, L), GOOD)
    assert not grant.exists()
    monkeypatch.setattr(I, "visudo", lambda *a: True)              # launcher does not answer
    with pytest.raises(I.Stop):
        I.install(L, _cfg(I, L), b"#!/bin/sh\nexit 0\n")
    assert not grant.exists()
    monkeypatch.setattr(I, "visudo", lambda *a: bool(a) or not grant.exists())  # bad once live
    with pytest.raises(I.Stop):
        I.install(L, _cfg(I, L), GOOD)
    assert not grant.exists()


# --- the app's side -------------------------------------------------------------------
def test_missing_launcher_is_one_plain_error(monkeypatch, tmp_path):
    monkeypatch.setattr(app_launch, "LAUNCHER", tmp_path / "nope")
    monkeypatch.setattr(app_launch.os, "geteuid", lambda: 1000)
    msg = app_launch.problem()
    assert "not installed" in msg and "tools/app_launcher_install.py" in msg and "\n" not in msg
    monkeypatch.setattr(app_launch.os, "geteuid", lambda: 0)   # a root neo-web needs none
    assert app_launch.problem() is None


@pytest.fixture()
def one_app(monkeypatch, tmp_path):
    """app_runner.run() on a one-script app, with no real sandbox reachable."""
    from neo.domain import app_automations as store
    from neo.domain import browser_broker, org_apps
    monkeypatch.setattr(org_apps, "get_spec", lambda s: {"egress_domains": ["example.com"]})
    monkeypatch.setattr(org_apps, "granted_permissions", lambda s: set())
    monkeypatch.setattr(org_apps, "pending_permissions", lambda s, spec=None: set())
    monkeypatch.setattr(store, "get_automation",
                        lambda s: {"source": "def run(app): return 1", "kind": "python", "version": 1})
    monkeypatch.setattr(store, "record_run", lambda *a, **k: 7)
    monkeypatch.setattr(store, "finish_run", lambda *a, **k: None)
    monkeypatch.setattr(app_runner, "RUNS_ROOT", tmp_path / "app-runs")
    monkeypatch.setattr(app_runner, "run_user", lambda: ("neo-apps", True))
    monkeypatch.setattr(app_runner.os, "geteuid", lambda: 1000)
    launcher = tmp_path / "launcher"
    launcher.write_text("x")
    monkeypatch.setattr(app_launch, "LAUNCHER", launcher)
    leased = []
    monkeypatch.setattr(browser_broker, "acquire", lambda **k: leased.append(k))
    return types.SimpleNamespace(launcher=launcher, leased=leased, runs=tmp_path / "app-runs")


def test_run_refuses_and_starts_nothing_without_the_launcher(one_app, monkeypatch):
    one_app.launcher.unlink()
    monkeypatch.setattr(subprocess, "Popen", lambda *a, **k: pytest.fail("started a process"))
    r = app_runner.run("demo_app", requester=None)
    assert r.status == "refused" and r.error == app_launch.not_installed_error()
    assert not one_app.runs.exists() and not one_app.leased


def test_run_goes_through_the_launcher(one_app, monkeypatch, L):
    real, seen = app_launch.launch, []

    def fake(run_dir, *, timeout_s, proxy_url):
        # Stand in for sudo + launcher: the real argument check, then the harness.
        code = ("import sys,os,subprocess;"
                f"sys.path.insert(0,{str(REPO / 'tools')!r});import app_launcher_root as L;"
                "i,_,_,_=L.validate(sys.argv[1:]);"
                f"d=os.path.join({str(one_app.runs)!r},i);"
                f"sys.exit(subprocess.call([sys.executable,{str(app_runner.REPO / 'neo/domain/app_harness.py')!r}],"
                "env={**os.environ,'NEO_APP_RUN_DIR':d}))")
        seen.append(Path(run_dir).name)
        return real(run_dir, timeout_s=timeout_s, proxy_url=proxy_url,
                    argv0=(sys.executable, "-c", code))
    monkeypatch.setattr(app_launch, "launch", fake)
    monkeypatch.setattr(app_runner, "REPO", REPO)
    r = app_runner.run("demo_app", requester=None, timeout_s=30)
    assert (r.status, r.result) == ("ok", 1), r.error
    assert L.RUN_ID_RE.fullmatch(seen[0])


@pytest.mark.parametrize("rc,err,status,text", [
    (78, "neo-app-launcher: refused: bad run id\n", "refused", "bad run id"),
    (124, "", "timeout", "exceeded 30s"),
    (70, "neo-app-launcher: could not complete the run: x\n", "infra", "could not complete"),
])
def test_launcher_outcomes(one_app, monkeypatch, rc, err, status, text):
    monkeypatch.setattr(app_launch, "launch",
                        lambda *a, **k: subprocess.CompletedProcess([], rc, "", err))
    r = app_runner.run("demo_app", requester=None, timeout_s=30)
    assert r.status == status and text in r.error


def _launch(code, timeout_s=30, tmp="/x/" + RUN_ID):
    return app_launch.launch(Path(tmp), timeout_s=timeout_s, proxy_url="http://" + PROXY,
                             argv0=("/bin/sh", "-c", code, "sh"))


def test_launch_passes_exactly_three_arguments():
    r = _launch('echo "$#|$1|$2|$3"; echo oops >&2; exit 3')
    assert r.stdout.strip() == f"3|{RUN_ID}|30|{PROXY}"
    assert r.returncode == 3 and r.stderr == "oops\n"


def test_launch_holds_the_lifeline_then_lets_go(monkeypatch, tmp_path):
    # stdin must stay open during a run ...
    r = _launch("timeout 1 cat; [ $? = 124 ] && exit 9; exit 4")
    assert r.returncode == 9
    # ... and close when we give up on it.
    mark = tmp_path / "stopped"
    with pytest.raises(subprocess.TimeoutExpired):
        _launch(f"cat; touch {mark}", timeout_s=1 - app_launch.OVERHEAD_S)
    assert mark.exists()


@pytest.mark.parametrize("line", ["sudo: a password is required", "sudo: /x: command not found",
                                  "Sorry, user neo is not allowed to execute"])
def test_sudo_refusal_names_the_installer(line):
    r = _launch(f"echo '{line}' >&2; exit 1")
    assert app_launch.refusal(r.returncode, r.stderr) == app_launch.not_installed_error()


def test_a_script_printing_the_refusal_line_is_not_a_refusal():
    line = "neo-app-launcher: refused: no"
    assert app_launch.refusal(1, line) is None
    assert app_launch.refusal(78, line) == "no"
    assert app_launch.refusal(78, "script: exit 78") is None


def test_a_sudo_warning_is_not_a_refusal():
    r = _launch("echo 'sudo: unable to resolve host x' >&2; exit 1")
    assert r.returncode == 1 and app_launch.refusal(r.returncode, r.stderr) is None


def test_results_are_read_without_following_links(tmp_path):
    secret = tmp_path / "secret"
    secret.write_text("s")
    link, fifo, plain = tmp_path / "l", tmp_path / "f", tmp_path / "p"
    link.symlink_to(secret)
    os.mkfifo(fifo)
    plain.write_text("ok")
    assert app_launch.read_result(plain) == "ok"
    assert app_launch.read_result(link) is None and app_launch.read_result(fifo) is None
    assert app_launch.read_result(tmp_path / "none") is None
    d = tmp_path / "run"
    (d / "scratch").mkdir(parents=True)
    (d / "scratch/final.png").write_text("x")
    assert app_launch.plain_file(d, "scratch", "final.png")
    (d / "scratch2").symlink_to(d / "scratch")
    assert app_launch.plain_file(d, "scratch2", "final.png") is None


def test_engines_refuse_plainly_when_not_root(monkeypatch, tmp_path):
    (tmp_path / ".git").mkdir()
    monkeypatch.setattr(engines, "_engine_auth", lambda *a: ({"K": "v"}, "m"))
    name = next(iter(engines.ENGINES))
    monkeypatch.setitem(engines.ENGINES, name, dataclasses.replace(
        engines.ENGINES[name], find_binary=lambda: "/bin/true"))
    monkeypatch.setattr(app_runner, "run_user", lambda: ("neo-apps", True))
    monkeypatch.setattr(engines.os, "geteuid", lambda: 1000)
    monkeypatch.setattr(engines, "prepare_checkout", lambda *a: pytest.fail("cloned"))
    r = engines.delegate(name, "x", repo=tmp_path, workspace=tmp_path)
    assert r.status == "refused" and r.error == engines.NEEDS_ROOT_ERROR


# --- M1, M2, M3 -------------------------------------------------------------------------
def test_each_proxy_keeps_its_own_allow_list():
    import socket

    from neo.domain import app_egress_proxy as pxy

    def ask(p, host):
        s = socket.create_connection((p.host, int(p.url.rsplit(":", 1)[1])), timeout=5)
        s.sendall(f"CONNECT {host}:443 HTTP/1.1\r\n\r\n".encode())
        line = s.recv(200).split(b"\r\n")[0]
        s.close()
        return line
    # .invalid never resolves, so an allowed name is refused too, after the list check.
    a = pxy.EgressProxy({"a.invalid"})
    assert a.denied == []
    seen = []
    real = pxy.allowed

    def spy(host, domains):
        seen.append((host, sorted(domains), real(host, domains)))
        return seen[-1][2]
    pxy.allowed = spy
    try:
        with a, pxy.EgressProxy({"b.invalid"}) as b:
            assert b"403" in ask(a, "b.invalid") and b"403" in ask(b, "a.invalid")
            assert a.denied == ["b.invalid"] and b.denied == ["a.invalid"]
            ask(a, "a.invalid"), ask(b, "b.invalid")
    finally:
        pxy.allowed = real
    assert seen == [("b.invalid", ["a.invalid"], False), ("a.invalid", ["b.invalid"], False),
                    ("a.invalid", ["a.invalid"], True), ("b.invalid", ["b.invalid"], True)]
    assert a.denied[0] == "b.invalid"              # still readable after the run


def test_a_huge_result_is_refused_plainly(one_app, monkeypatch, tmp_path):
    big = tmp_path / "big"
    with open(big, "wb") as f:
        f.truncate(app_launch.RESULT_MAX + 1)
    with pytest.raises(ValueError, match="over 4 MB"):
        app_launch.read_result(big)
    with open(big, "wb") as f:
        f.write(b"x" * app_launch.RESULT_MAX)
    assert len(app_launch.read_result(big)) == app_launch.RESULT_MAX

    def fake(run_dir, **k):
        with open(run_dir / "result.json", "wb") as f:
            f.truncate(app_launch.RESULT_MAX + 1)
        return subprocess.CompletedProcess([], 0, "", "")
    monkeypatch.setattr(app_launch, "launch", fake)
    r = app_runner.run("demo_app", requester=None, timeout_s=30)
    assert r.status == "script_error" and "over 4 MB" in r.error


def test_output_is_capped_on_both_paths():
    code = "echo first; head -c 20000000 /dev/zero | tr '\\0' x; echo; echo last; exit 5"
    for r in (_launch(code), app_launch.run_capped(["/bin/sh", "-c", code], timeout=30)):
        assert r.returncode == 5 and len(r.stdout) < 80_000
        assert r.stdout.startswith("first\n") and r.stdout.endswith("last\n")
    with pytest.raises(subprocess.TimeoutExpired):
        app_launch.run_capped(["/bin/sleep", "30"], timeout=0.3)


def test_a_root_neo_web_starts_the_sandbox_itself_and_caps_output(one_app, monkeypatch):
    monkeypatch.setattr(app_launch, "needed", lambda: False)
    monkeypatch.setattr(app_launch, "launch", lambda *a, **k: pytest.fail("used the launcher"))
    monkeypatch.setattr(app_runner, "run_user", lambda: (pwd.getpwuid(ME).pw_name, True))
    seen = []

    def fake(argv, *, timeout):
        seen.append((argv[0], timeout))
        return subprocess.CompletedProcess(argv, 1, "", "nothing")
    monkeypatch.setattr(app_launch, "run_capped", fake)
    monkeypatch.setattr(subprocess, "run", lambda a, **k: (
        subprocess.CompletedProcess(a, 0, "", "") if a[0] == "journalctl"
        else pytest.fail("started it some other way")))
    app_runner.run("demo_app", requester=None, timeout_s=30)
    assert seen == [("systemd-run", 90)]


def test_private_files_are_never_written_through_a_link(tmp_path):
    away = tmp_path / "away"
    away.write_text("keep")
    (tmp_path / "f").symlink_to(away)
    with pytest.raises(OSError):
        app_runner.write_private(tmp_path / "f", "x")
    assert away.read_text() == "keep"


def test_run_directories_are_private(one_app, monkeypatch, tmp_path):
    old = one_app.runs / "old_app-1600000000-00000000"
    old.mkdir(parents=True)
    os.chmod(old, 0o755)
    os.chmod(one_app.runs, 0o755)
    away = tmp_path / "away"
    away.mkdir()
    os.chmod(away, 0o755)
    (one_app.runs / "link").symlink_to(away)
    from neo.domain import org_apps
    monkeypatch.setattr(org_apps, "granted_permissions", lambda s: {"files"})
    given = tmp_path / "in.txt"
    given.write_text("x")
    modes = {}

    def fake(run_dir, **k):
        for p in [run_dir, *run_dir.rglob("*")]:
            modes[str(p.relative_to(run_dir))] = stat.S_IMODE(p.stat().st_mode)
        return subprocess.CompletedProcess([], 1, "", "")
    monkeypatch.setattr(app_launch, "launch", fake)
    mask = os.umask(0)
    try:
        r = app_runner.run("demo_app", requester=None, timeout_s=30, files=[str(given)])
    finally:
        os.umask(mask)
    assert modes, r.error
    assert modes == {".": 0o700, "scratch": 0o700, "files": 0o700, "files/in.txt": 0o600,
                     "script.py": 0o600, "run.json": 0o600, "identity.json": 0o600}
    assert stat.S_IMODE(old.stat().st_mode) == stat.S_IMODE(one_app.runs.stat().st_mode) == 0o700
    assert stat.S_IMODE(away.stat().st_mode) == 0o755      # links are not followed


# --- H1: only a signed release changes these files --------------------------------------
def test_local_changes_may_not_touch_the_launcher(tmp_path, monkeypatch):
    lm = _load("neo_localmods")
    sys.path.insert(0, str(REPO / "tools"))
    import neo_packaged
    repo = tmp_path / "r"

    def git(*a):
        return subprocess.run(["git", "-C", str(repo), "-c", "user.name=t", "-c", "user.email=t@t",
                               *a], check=True, capture_output=True, text=True).stdout.strip()

    def commit(**files):
        for name, text in files.items():
            p = repo / name.replace("__", "/").replace("_py", ".py")
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_text(text)
        git("add", "-A")
        git("commit", "-qm", "x")
        return git("rev-parse", "HEAD")
    repo.mkdir()
    git("init", "-q", "-b", "local")
    commit(a="1")
    git("tag", "vendor/1")
    running = commit(tools__app_launcher_root_py="v1")     # already running here
    plain = commit(a="2")
    import io
    neo_packaged.check_paths(repo / ".git", running, plain)         # carried along: fine
    lm.export(plain, "1", io.BytesIO(), repo / ".git")
    git("update-ref", "refs/heads/local", running)
    git("checkout", "-q", "--detach", plain)
    bad = commit(tools__app_launcher_root_py="v2")
    with pytest.raises(neo_packaged.Refused, match="app_launcher_root"):
        neo_packaged.check_paths(repo / ".git", running, bad)
    with pytest.raises(lm.ModsError, match="app_launcher_root"):
        lm.export(bad, "1", io.BytesIO(), repo / ".git")


# --- the post-install check --------------------------------------------------------
def test_check_script_matches_the_launcher(I, L, monkeypatch, tmp_path):
    C = _load("app_launcher_check")
    assert C.EXTRAS == list(L.EXTRAS)
    ns = {}
    exec(compile(C.PROBE, "probe", "exec"), ns)
    assert all(callable(ns[f]) for f in ("run", "fill", "big", "fail", "sleep", "page"))
    monkeypatch.setattr(app_runner, "RUNS_ROOT", tmp_path / "app-runs")
    d = C.make_run("big")
    assert L.RUN_ID_RE.fullmatch(d.name)
    assert not [p for p in (d, *d.rglob("*")) if p.stat().st_mode & 0o077]

    # The same description the launcher gives the unit.
    argv = L.unit_argv(_cfg(I, L), "neo-apps-2", d.name, 5, "127.88.0.1", 2000, SRC)
    desc = argv[argv.index("--description") + 1]

    def show(argv, **_):
        mine = argv[-1] == "neo-app-run-neo-apps-2.service"
        return types.SimpleNamespace(stdout="Description=%s\nActiveState=%s\n" % (
            (desc, "active") if mine else (argv[-1], "inactive")))
    monkeypatch.setattr(C.subprocess, "run", show)
    users = ["neo-apps-1", "neo-apps-2"]
    assert C.running(users) == C.running(users, d) == ["neo-apps-2"]
    assert C.running(users, Path("other")) == []


# -- a run alone, for checking a change to Neo ----------------------------------

def test_a_change_is_checked_alone_with_more_room(L, monkeypatch):
    rid = "neo_change-1700000000-0a1b2c3d"
    assert L.validate([rid, "3600", "change"]) == (rid, 3600, None, "change")
    cfg = {"data": "/d/neo", "venv": "/v", "harness": "/h", "browsers": "/b", "hide": [],
           "without": [], "python": "/v/p"}
    argv = L.unit_argv(cfg, "u-1", rid, 100, None, "change", "/s")
    small = L.unit_argv(cfg, "u-1", rid, 100, None, "none", "/s")
    assert "PrivateNetwork=yes" in argv
    assert [a for a in argv if a not in small] == ["IPAddressAllow=localhost", "MemoryMax=4G"]
    assert argv.index("MemoryMax=4G") > argv.index("MemoryMax=2G")   # the later one counts
    assert not [a for a in argv if "PROXY" in a.upper()]
    # localhost only together with a network of its own
    assert "IPAddressAllow=localhost" not in L.unit_argv(cfg, "u-1", rid, 100, "127.88.3.4", 40123, "/s")
