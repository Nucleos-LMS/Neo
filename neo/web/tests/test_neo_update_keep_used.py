"""An update never deletes a release, or its venv, while a process uses it.

Usage is read from a /proc tree built here (the real one also lists other
accounts' processes, which a test may not read), plus one test against a real
process.
"""
from __future__ import annotations

import errno
import importlib.util
import json
import os
import shutil
import subprocess
import sys
import tarfile
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[3]
_spec = importlib.util.spec_from_file_location("neo_update_keep_used", ROOT / "neo" / "install" / "neo_update.py")
nu = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(nu)

OLD, OLD_LOCAL = "2026.12.24.2", "2026.12.24.2+local.1"
NEW = ["2026.12.25.1", "2026.12.25.2", "2026.12.25.3"]
SECRET = "do-not-print-me"


class Box:
    def __init__(self, tmp: Path, capsys):
        self.capsys = capsys
        self.L = nu.Layout(str(tmp / "opt"), str(tmp / "var"), str(tmp / "etc"))
        self.proc = tmp / "proc"
        self.proc.mkdir()
        self.logs: list[str] = []
        self.n = 0
        self.process(1, cmdline=["/sbin/init"])
        for v in [OLD, *NEW]:
            self.release(v)
        nu.flip(self.L, self.L.releases / NEW[-1])

    def release(self, ver: str, base: str | None = None) -> Path:
        self.n += 1
        p = self.L.releases / ver
        (p / "tools").mkdir(parents=True)
        (p / "tools" / "detach.py").write_text("")
        local = f', "local": {{"base": "{base}"}}' if base else ""
        (p / "MANIFEST.json").write_text(f'{{"version": "{ver}"{local}}}')
        venv = self.L.venvs / f"app-{ver}"
        (venv / "bin").mkdir(parents=True)
        os.symlink(venv, p / ".venv")
        os.utime(p, (1000 + self.n, 1000 + self.n))
        return p

    def process(self, pid: int, *, exe="/usr/bin/python3", cwd="/", cmdline=("python3",),
                environ=(), maps="", mountinfo="", fds=()) -> Path:
        d = self.proc / str(pid)
        (d / "fd").mkdir(parents=True)
        for name, target in (("exe", exe), ("cwd", cwd), ("root", "/")):
            os.symlink(target, d / name)
        for i, target in enumerate(fds):
            os.symlink(target, d / "fd" / str(i))
        (d / "cmdline").write_bytes(b"".join(str(a).encode() + b"\0" for a in cmdline))
        (d / "environ").write_bytes(b"".join(str(a).encode() + b"\0" for a in environ))
        (d / "maps").write_text(maps)
        (d / "mountinfo").write_text(mountinfo)
        return d

    def exits(self, pid: int) -> None:
        shutil.rmtree(self.proc / str(pid))

    def prune(self) -> list[str]:
        removed = nu.prune(self.L)
        self.logs += self.capsys.readouterr().out.splitlines()
        return removed

    def left(self) -> set[str]:
        return {p.name for p in self.L.releases.iterdir()}

    def venvs(self) -> set[str]:
        return {p.name for p in self.L.venvs.iterdir()}

    @property
    def text(self) -> str:
        return "\n".join(self.logs)


@pytest.fixture
def box(tmp_path, monkeypatch, capsys):
    b = Box(tmp_path, capsys)
    monkeypatch.setattr(nu, "PROC", b.proc, raising=False)
    return b


def _ways(rel: Path) -> dict[str, dict]:
    f = rel / "tools" / "detach.py"
    return {
        "cmdline": {"cmdline": ["python3", str(f), "run"]},
        "cmdline-inside-a-shell-line": {"cmdline": ["sh", "-c", f"cd {rel}&& exec run"]},
        "cmdline-relative": {"cwd": str(rel.parents[1]), "cmdline": ["python3", f"releases/{rel.name}/tools/detach.py"]},
        "cwd": {"cwd": str(rel)},
        "exe": {"exe": str(rel / "bin" / "tool")},
        "exe-deleted": {"exe": f"{rel}/bin/tool (deleted)"},
        "open-file": {"fds": ["/dev/null", str(f)]},
        "mapped-file": {"maps": f"7f00-7f01 r-xp 00000000 fd:01 42   {rel}/lib/x.so\n"},
        # how a sandboxed app service holds one: only its private mounts name it
        "mount": {"mountinfo": f"329 337 253:1 {f} /app/x.py ro shared:1 - ext4 /dev/vda1 rw\n"},
        "environment": {"environ": ["A=1", f"PATH={rel}/tools/shims:/usr/bin", f"TOKEN={SECRET}"]},
    }


@pytest.mark.parametrize("way", list(_ways(Path("/a/b/c"))))
def test_a_release_in_use_stays_until_its_process_exits(box, way):
    box.process(4242, **_ways(box.L.releases / OLD)[way])
    assert box.prune() == []
    assert OLD in box.left() and f"app-{OLD}" in box.venvs()
    line = next(x for x in box.logs if OLD in x and "4242" in x)
    assert "keeping" in line

    box.exits(4242)
    assert set(box.prune()) == {OLD, f"venv:app-{OLD}"}
    assert box.left() == set(NEW) and box.venvs() == {f"app-{v}" for v in NEW}


def test_an_unused_release_goes_and_nothing_is_logged(box):
    assert set(box.prune()) == {OLD, f"venv:app-{OLD}"}
    assert box.logs == []


def test_environment_values_are_never_logged(box):
    box.process(77, **_ways(box.L.releases / OLD)["environment"])
    box.process(78, cmdline=["tool", f"--password={SECRET}", str(box.L.releases / OLD)])
    box.prune()
    assert "77" in box.text and "78" in box.text
    assert SECRET not in box.text and "TOKEN" not in box.text and "shims" not in box.text


@pytest.mark.parametrize("used,gone", [(OLD_LOCAL, None), (OLD, OLD_LOCAL)])
def test_a_name_that_starts_like_another_is_not_confused(box, used, gone):
    p = box.release(OLD_LOCAL, base=OLD)
    os.utime(p, (1, 1))
    box.process(9, cwd=str(box.L.releases / used), cmdline=["x", f"{box.L.releases}/{used}/a"])
    box.prune()
    # the signed release under a kept local one stays with it, as before
    assert box.left() == set(NEW) | {OLD} | (set() if gone else {OLD_LOCAL})


def test_a_longer_version_number_is_a_different_release(box):
    box.process(9, cmdline=["x", f"{box.L.releases}/{OLD}1/a", f"{box.L.releases}/{OLD}-rc/a"],
                cwd=f"{box.L.releases}-old/{OLD}")
    box.prune()
    assert OLD not in box.left()


def test_a_path_that_ends_a_sentence_still_counts(box):
    box.process(9, cmdline=["agent", f"work in {box.L.releases}/{OLD}."])
    box.prune()
    assert OLD in box.left()


def test_a_prefix_reached_through_a_link_still_counts(box, tmp_path):
    os.symlink(tmp_path / "opt", tmp_path / "alias")
    box.L = nu.Layout(str(tmp_path / "alias"), str(tmp_path / "var"), str(tmp_path / "etc"))
    box.process(9, cwd=str(tmp_path / "opt" / "releases" / OLD))     # what the kernel reports
    box.prune()
    assert OLD in box.left()


@pytest.mark.parametrize("top", ["", "opt", "opt/releases"])
def test_a_mount_is_seen_when_neo_has_its_own_file_system(box, tmp_path, monkeypatch, top):
    fs = (tmp_path / top).resolve()
    monkeypatch.setattr(nu.os.path, "ismount", lambda p: Path(p) in (fs, Path("/")))
    shown = "/" + str((box.L.releases / OLD / "x.py").resolve().relative_to(fs))
    box.process(9, mountinfo=f"329 337 253:1 {shown} /app/x.py ro shared:1 - ext4 /dev/vdb1 rw\n")
    box.prune()
    assert OLD in box.left()


def test_a_venv_in_use_stays_when_no_release_links_to_it(box):
    v = box.L.venvs / "app-orphan"
    v.mkdir()
    box.process(9, maps=f"7f00-7f01 r-xp 00000000 fd:01 42   {v}/lib/x.so\n")
    box.prune()
    assert "app-orphan" in box.venvs() and OLD not in box.left()
    assert any("app-orphan" in x and "9" in x for x in box.logs)
    box.exits(9)
    assert box.prune() == ["venv:app-orphan"]


def _refuse(monkeypatch, path: Path, err: int):
    """Reading PATH fails with ERR, whichever way the code reads it."""
    def wrap(real):
        def f(p, *a, **k):
            if not isinstance(p, int) and os.fspath(p) == str(path):
                raise OSError(err, os.strerror(err), str(path))
            return real(p, *a, **k)
        return f
    for name in ("readlink", "listdir", "scandir", "open"):
        monkeypatch.setattr(nu.os, name, wrap(getattr(os, name)))
    monkeypatch.setattr(nu, "open", wrap(open), raising=False)


@pytest.mark.parametrize("entry", ["exe", "cwd", "cmdline", "environ", "maps", "mountinfo", "fd"])
def test_an_unreadable_process_keeps_the_release_and_says_why(box, monkeypatch, entry):
    d = box.process(55)
    _refuse(monkeypatch, d / entry, errno.EACCES)
    assert box.prune() == []
    assert OLD in box.left()
    assert "55" in box.text and "Permission denied" in box.text and OLD in box.text


@pytest.mark.parametrize("err", [errno.ENOENT, errno.ESRCH])
@pytest.mark.parametrize("entry", ["exe", "cmdline", "environ", "maps", "fd"])
def test_a_process_that_vanished_is_not_a_user(box, monkeypatch, entry, err):
    d = box.process(55)
    _refuse(monkeypatch, d / entry, err)
    assert OLD in box.prune()


def test_no_exe_link_does_not_hide_the_rest(box):
    d = box.process(55, cwd=str(box.L.releases / OLD))
    (d / "exe").unlink()
    box.prune()
    assert OLD in box.left()


@pytest.mark.parametrize("how", ["missing", "empty", "hidden", "crash"])
def test_usage_that_cannot_be_read_keeps_everything(box, monkeypatch, how):
    if how == "missing":
        shutil.rmtree(box.proc)
    elif how == "empty":
        box.exits(1)
    elif how == "hidden":               # other accounts' processes are hidden from us
        box.exits(1)
        box.process(55)
    else:
        def boom(*a, **k):
            raise ValueError(SECRET)
        monkeypatch.setattr(nu, "_process_refs", boom)
    assert box.prune() == []
    assert OLD in box.left() and f"app-{OLD}" in box.venvs()
    assert "cannot tell" in box.text and OLD in box.text and SECRET not in box.text


def test_more_than_three_on_disk_is_said_once_with_names(box):
    box.process(9, cwd=str(box.L.releases / OLD))
    box.prune()
    lines = [x for x in box.logs if "4 releases on disk" in x]
    assert len(lines) == 1 and all(v in lines[0] for v in [OLD, *NEW]) and "free" in lines[0]


def test_processes_are_only_read_when_something_would_be_deleted(box, monkeypatch):
    box.prune()
    monkeypatch.setattr(nu, "_process_refs", lambda *a, **k: pytest.fail("read"), raising=False)
    assert box.prune() == [] and box.logs == []


def test_a_real_process_is_seen(box, monkeypatch):
    """The kernel's own /proc, for a process this account may read."""
    rel = box.L.releases / OLD
    p = subprocess.Popen([sys.executable, "-c", "print(1, flush=True); input()"], cwd=rel,
                         stdin=subprocess.PIPE, stdout=subprocess.PIPE)
    try:
        p.stdout.readline()
        os.symlink(f"/proc/{p.pid}", box.proc / str(p.pid))
        box.prune()
        assert OLD in box.left() and str(p.pid) in box.text
    finally:
        p.communicate(b"\n")
    box.prune()
    assert OLD not in box.left()


def test_a_long_list_of_unreadable_processes_is_cut_short():
    assert nu._pids(range(300, 310), 5) == "300, 301, 302, 303, 304 and 5 more"
    assert nu._pids([7, 3], 5) == "3, 7"
    assert nu._pids(range(8)) == "0, 1, 2, 3, 4, 5, 6, 7"  # the ones in use are all named


def _package(tmp: Path, ver: str, text: str = "new") -> Path:
    d = tmp / "pkg" / f"neo-{ver}"
    (d / "tools").mkdir(parents=True)
    (d / "tools" / "detach.py").write_text(text)
    (d / "MANIFEST.json").write_text(json.dumps({"name": "neo", "version": ver}))
    out = tmp / "pkg" / f"neo-{ver}.tar.gz"
    with tarfile.open(out, "w:gz") as tf:
        tf.add(d, arcname=d.name)
    return out


def test_installing_a_version_on_disk_never_replaces_one_in_use(box, tmp_path):
    rel, tar = box.L.releases / OLD, _package(tmp_path, OLD)
    box.process(4242, cwd=str(rel))
    with pytest.raises(nu.UpdateError) as e:
        nu.unpack(tar, box.L)
    assert e.value.kind == "in-use" and OLD in str(e.value) and "process 4242" in str(e.value)
    said = nu.user_message(err=e.value, current=NEW[-1])
    assert "process 4242" in said and "Nothing was changed" in said
    assert (rel / "tools" / "detach.py").read_text() == "" and (rel / ".venv").is_symlink()
    assert box.left() == {OLD, *NEW}            # and no half-unpacked folder

    box.exits(4242)
    assert nu.unpack(tar, box.L)[0] == rel
    assert (rel / "tools" / "detach.py").read_text() == "new"


def test_installing_a_version_on_disk_is_refused_when_use_cannot_be_told(box, tmp_path):
    box.exits(1)
    with pytest.raises(nu.UpdateError) as e:
        nu.unpack(_package(tmp_path, OLD), box.L)
    assert e.value.kind == "in-use" and "cannot tell" in str(e.value)
    assert (box.L.releases / OLD / "tools" / "detach.py").read_text() == ""


def test_a_version_that_is_not_on_disk_does_not_need_the_process_list(box, tmp_path, monkeypatch):
    monkeypatch.setattr(nu, "_usage", lambda *_: pytest.fail("read"))
    assert nu.unpack(_package(tmp_path, "2026.12.26.1"), box.L)[0].name == "2026.12.26.1"


# -- a release that only lists its desktop apps --------------------------------

def _apps(box, ver: str, listed: bool) -> str:
    d = box.L.releases / ver / "neo/web/static/desktop"
    d.mkdir(parents=True)
    if not listed:
        (d / "Neo-1.0-arm64.tgz").write_bytes(b"app")
        return ""
    sha = ver[-1] * 64
    (d / "downloads.json").write_text(json.dumps(
        {"files": {"Neo-1.1-arm64.tgz": {"sha256": sha, "size": 3},
                   "Neo-Setup.exe": {"sha256": "f" * 64, "size": 9}}}))
    return sha


def _times(box) -> None:
    for i, v in enumerate([OLD, *NEW]):
        os.utime(box.L.releases / v, (1000 + i, 1000 + i))


def test_the_last_release_with_apps_stays_until_the_new_ones_are_downloaded(box):
    _apps(box, OLD, listed=False)
    shas = [_apps(box, v, listed=True) for v in NEW]
    _times(box)
    box.prune()
    assert box.left() == {OLD, *NEW}
    store = box.L.data / "desktop-files"
    store.mkdir(parents=True)
    (store / shas[-1]).write_bytes(b"ap")       # not all of it yet
    box.prune()
    assert OLD in box.left()
    (store / shas[-1]).write_bytes(b"app")
    box.prune()
    assert box.left() == set(NEW)


def test_apps_put_in_place_on_the_server_keep_no_old_release(box):
    _apps(box, OLD, listed=False)
    for v in NEW:
        _apps(box, v, listed=True)
    _times(box)
    m = box.L.data / "static/desktop/manifest.json"
    m.parent.mkdir(parents=True)
    m.write_text("{}")
    box.prune()
    assert box.left() == set(NEW)


def test_a_broken_list_does_not_stop_an_update(box):
    _apps(box, NEW[-1], listed=True)
    (box.L.releases / NEW[-1] / "neo/web/static/desktop/downloads.json").write_text("[1]")
    _times(box)
    box.prune()
    assert box.left() == set(NEW)
