"""An update brings the units an older Neo wrote for its service apps up to date,
and what it could not do is told, never silent."""
from __future__ import annotations

import os
import subprocess
import types
from pathlib import Path

import pytest

from neo.domain import app_service, app_units_upgrade as auu
from neo.install import neo_update as nu

pytestmark = pytest.mark.usefixtures("settings_there")

UNIT = "neo-app-tracker-egress.service"
SPEC = {"slug": "tracker", "kind": "service", "egress_domains": ["api.example.org"]}


@pytest.fixture
def box(tmp_path, monkeypatch):
    """A folder of units, a source tree, and a systemd that only writes down."""
    repo, units, proc = tmp_path / "repo", tmp_path / "units", tmp_path / "proc"
    for rel in ("neo/domain/app_egress_proxy.py", "neo/core/net_reach.py"):
        (repo / rel).parent.mkdir(parents=True, exist_ok=True)
        (repo / rel).write_text(f"# new {rel}\n")
    units.mkdir()
    proc.mkdir()
    monkeypatch.setattr(app_service, "_domains", lambda slug, spec: ["api.example.org"])
    new = app_service.egress_unit_text("tracker", SPEC, port=21007, user="app-tracker", repo=repo)
    line = f"BindReadOnlyPaths={repo}/neo/core/net_reach.py:{app_service.IN_APP}/net_reach.py\n"
    assert new.count(line) == 1
    b = types.SimpleNamespace(repo=repo, units=units, unit=units / UNIT, new=new,
                              old=new.replace(line, ""), did=[], pid="0", fail=set(), proc=proc)

    def systemctl(*a):
        if a[0] in b.fail:
            raise OSError(f"{a[0]} refused")
        if a[0] == "show":
            return b.pid if "MainPID" in a else "no"
        b.did.append(a)
        return ""
    monkeypatch.setattr(auu, "_systemctl", systemctl)
    monkeypatch.setattr(auu, "PROC", proc)
    b.run = lambda: auu.main(str(units), str(tmp_path / "nginx.conf"))
    return b


def _running(box, *, proxy: str | None = None, check: str | None = None):
    box.pid = "77"
    at = box.proc / "77" / "root" / app_service.IN_APP.lstrip("/")
    at.mkdir(parents=True, exist_ok=True)
    new = {"egress_proxy.py": "# new neo/domain/app_egress_proxy.py\n",
           "net_reach.py": "# new neo/core/net_reach.py\n"}
    for name, body in (("egress_proxy.py", proxy or new["egress_proxy.py"]), ("net_reach.py", check)):
        if body:
            (at / name).write_text(new[name] if body == "new" else body)


def test_an_old_unit_becomes_what_neo_writes_today(box, capsys):
    box.unit.write_text(box.old)
    os.utime(box.unit, (1000, 1000))
    box.run()
    assert box.unit.read_text() == box.new
    assert box.unit.stat().st_mtime == 1000             # whose app wrote it is told by this
    assert box.did == [("daemon-reload",)]
    out = capsys.readouterr()
    assert UNIT in out.out and out.err == ""
    box.run()                                           # nothing left to do
    assert box.did == [("daemon-reload",)] and capsys.readouterr().out.strip() == ""
    assert [f.name for f in box.units.iterdir()] == [UNIT]


@pytest.mark.parametrize("what", ["no source", "not ours", "link", "disk"])
def test_a_failed_rewrite_is_told_and_leaves_the_unit(box, what, capsys, monkeypatch):
    body = box.old
    if what == "no source":
        (box.repo / "neo/core/net_reach.py").unlink()
    if what == "not ours":
        body = "[Service]\nExecStart=/bin/true\n"
    if what == "link":
        real = box.units / "elsewhere"
        real.write_text(body)
        box.unit.symlink_to(real)
    else:
        box.unit.write_text(body)
    if what == "disk":
        def full(*a):
            raise OSError("No space left on device")
        monkeypatch.setattr(auu.os, "replace", full)
    other = box.units / "neo-app-zebra-egress.service"
    if what in ("not ours", "link"):                    # one bad unit does not stop the next
        other.write_text(box.old)
    box.run()
    err = capsys.readouterr().err
    assert UNIT in err and "older address check" in err
    assert box.unit.read_text() == body
    if other.exists():
        assert other.read_text() == box.new


def test_a_reload_that_fails_is_told(box, capsys):
    box.unit.write_text(box.old)
    box.fail = {"daemon-reload"}
    box.run()
    assert "daemon-reload refused" in capsys.readouterr().err


@pytest.mark.parametrize("has, again", [
    ({"check": None}, True), ({"check": "# old\n"}, True),
    ({"check": "new", "proxy": "# old\n"}, True), ({"check": "new"}, False)])
def test_only_a_way_out_on_older_code_starts_again(box, has, again, capsys):
    box.unit.write_text(box.new)
    _running(box, **has)
    box.run()
    assert box.did == ([("try-restart", UNIT)] if again else [])
    assert capsys.readouterr().err == ""


def test_a_unit_that_could_not_be_changed_does_not_start_again_on_every_run(box, capsys):
    """Its process has not the new file, and starting it again would not bring it."""
    (box.repo / "neo/core/net_reach.py").rename(box.repo / "away")
    box.unit.write_text(box.old)
    _running(box)
    box.run()
    assert box.did == [] and "older address check" in capsys.readouterr().err


def test_a_unit_changed_by_another_meanwhile_is_not_written_over(box, capsys, monkeypatch):
    box.unit.write_text(box.old)
    chmod = os.chmod
    monkeypatch.setattr(auu.os, "chmod", lambda p, m: (chmod(p, m), box.unit.write_text(box.old + "# theirs\n")))
    box.run()
    assert box.unit.read_text() == box.old + "# theirs\n"
    assert "changed meanwhile" in capsys.readouterr().err
    assert [f.name for f in box.units.iterdir()] == [UNIT]


def test_a_way_out_that_does_not_start_again_is_told(box, capsys):
    box.unit.write_text(box.new)
    _running(box, check="# old\n")
    box.fail = {"try-restart"}
    box.run()
    assert f"{UNIT} still runs its older address check: try-restart refused" in capsys.readouterr().err


OLD_CONF = ("location ~ ^/(?<echo_token>[^/]+)/(?<echo_rest>.*)$ {\n"
            "location ~ ^/a/(?<echo_token2>[^/]+)/x/(?<other>[^/]+)$ {\n")


@pytest.mark.parametrize("refuses", [None, "nginx", "reload"])
def test_the_older_nginx_rule_for_tokens(box, tmp_path, monkeypatch, capsys, refuses):
    conf = tmp_path / "nginx.conf"
    conf.write_text(OLD_CONF)
    monkeypatch.setattr(auu.subprocess, "run", lambda cmd, **k: types.SimpleNamespace(
        returncode=int(refuses == "nginx"), stdout="", stderr="bad file" if refuses == "nginx" else ""))
    box.fail = {refuses} if refuses else set()
    box.run()
    err = capsys.readouterr().err
    if refuses:
        assert conf.read_text() == OLD_CONF and "older rule for app addresses" in err
        box.fail.clear()
        monkeypatch.setattr(auu.subprocess, "run", lambda cmd, **k: types.SimpleNamespace(
            returncode=0, stdout="", stderr=""))
        box.run()                                       # the next run tries again
    assert conf.read_text() == OLD_CONF.replace("<echo_token>[^/]+", "<echo_token>[A-Za-z0-9_.-]+").replace(
        "<echo_token2>[^/]+", "<echo_token2>[A-Za-z0-9_.-]+")
    assert box.did == [("reload", "nginx")]


def test_an_nginx_rule_written_but_never_loaded_is_loaded_by_the_next_run(box, tmp_path, monkeypatch):
    conf = tmp_path / "nginx.conf"
    conf.write_text(OLD_CONF)

    def killed(*a, **k):
        raise RuntimeError
    monkeypatch.setattr(auu.subprocess, "run", killed)
    write = auu._write
    monkeypatch.setattr(auu, "_write", lambda dest, body, was: write(dest, body, was) if body != OLD_CONF else None)
    with pytest.raises(RuntimeError):                   # and it could not put it back
        box.run()
    assert conf.read_text() != OLD_CONF and box.did == []
    monkeypatch.setattr(auu.subprocess, "run", lambda cmd, **k: types.SimpleNamespace(
        returncode=0, stdout="", stderr=""))
    box.run()
    assert box.did == [("reload", "nginx")]
    box.run()
    assert box.did == [("reload", "nginx")]


def test_it_reads_the_file_neo_writes():
    assert auu.NGINX_CONF == nu.NGINX_APPS == str(app_service.NGINX_CONF)


# --- the updater ---------------------------------------------------------------

def _vendor(tmp_path, monkeypatch, **tools: str):
    vendor = tmp_path / "vendor"
    (vendor / "neo" / "domain").mkdir(parents=True)
    for name, body in tools.items():
        (vendor / "neo" / "domain" / f"{name}.py").write_text(body)
    units = tmp_path / "units"
    units.mkdir(exist_ok=True)
    monkeypatch.setattr(nu, "SYSTEMD_DIR", units)
    monkeypatch.setattr(nu.os, "geteuid", lambda: 0)
    run = subprocess.run
    monkeypatch.setattr(nu.subprocess, "run", lambda cmd, **k: types.SimpleNamespace(
        stdout="no", stderr="", returncode=0) if cmd[0] == "systemctl" else run(cmd, **k))
    return nu.SystemOps(types.SimpleNamespace(vendor=vendor, root=tmp_path / "opt"))


def test_the_updater_runs_the_signed_tool_and_keeps_what_it_says(tmp_path, monkeypatch, capsys):
    real = Path(auu.__file__).read_text()
    ops = _vendor(tmp_path, monkeypatch, app_cred_unit="", app_units_upgrade=real)
    monkeypatch.setattr(nu, "NGINX_APPS", str(tmp_path / "none.conf"))
    (tmp_path / "units" / UNIT).write_text("[Service]\n")
    left = ops.secure_app_units()
    assert f"{UNIT} keeps its older address check: not a unit Neo wrote" in left
    assert left in capsys.readouterr().err


@pytest.mark.parametrize("body, says", [("raise SystemExit(3)", "gave 3"), ("1/0", "ZeroDivisionError"),
                                        ("print('fine')", "")])
def test_a_tool_that_dies_is_told_and_the_other_still_runs(tmp_path, monkeypatch, body, says):
    ran = tmp_path / "ran"
    ops = _vendor(tmp_path, monkeypatch, app_cred_unit=body,
                  app_units_upgrade=f"open({str(ran)!r}, 'w')")
    left = ops.secure_app_units()
    assert (says in left) if says else left == ""
    assert ran.exists()


def test_the_first_and_the_last_of_many_lines_are_kept(tmp_path, monkeypatch):
    ops = _vendor(tmp_path, monkeypatch, app_cred_unit="", app_units_upgrade=(
        "import sys\nfor i in range(40): print(f'unit{i:02} keeps its older address check', file=sys.stderr)"))
    left = ops.secure_app_units()
    assert "unit00" in left and "unit39" in left and "40 lines" in left and len(left) < 800


def test_settings_shows_what_is_left_until_it_is_done(tmp_path):
    layout = nu.Layout(str(tmp_path / "opt"), str(tmp_path / "var"), str(tmp_path / "etc"))
    layout.data.mkdir(parents=True)
    answer = ["x keeps its older address check"]

    def ask():
        if isinstance(answer[0], Exception):
            raise answer[0]
        return answer[0]
    up = nu.Updater(layout, ops=types.SimpleNamespace(secure_app_units=ask), log=lambda m: None)
    kept = lambda: nu.Status(layout).read().get("app_units_problem")  # noqa: E731
    up.secure_app_units()
    assert kept() == answer[0]
    answer[0] = RuntimeError("boom")                    # an update is never stopped by it
    up.secure_app_units()
    assert kept() == "RuntimeError: boom"
    answer[0] = ""
    up.secure_app_units()
    assert kept() is None
