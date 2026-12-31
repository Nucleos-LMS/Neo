"""A change's own code (its tests, its imports, its web build) runs in the app sandbox
or not at all: never as the account that can read this Neo's credentials."""
import io
import json
import os
import shutil
import subprocess
import sys
import tarfile
from pathlib import Path

import pytest

from neo.domain import app_launch
from tools import change_box, neo_localmods as lm, neo_packaged as pk

STANDIN = Path(__file__).with_name("standin_launcher.py")
WHO = ["-c", "user.name=t", "-c", "user.email=t@example.com"]


@pytest.fixture
def box(tmp_path, monkeypatch):
    """The stand-in launcher, and a list of every program started outside it."""
    data = tmp_path / "data"
    (data / "app-runs").mkdir(parents=True)
    monkeypatch.setenv("NEO_DATA", str(data))
    monkeypatch.setitem(sys.modules, "_neo_change_box", change_box)
    monkeypatch.setitem(sys.modules, "_neo_localmods", lm)
    monkeypatch.setattr(change_box, "_runs_root", lambda: data / "app-runs")
    real, seen = app_launch.launch, []

    def launch(run_dir, *, argv0=None, **kw):
        seen.append({"dir": run_dir, "script": (run_dir / "script.py").read_text(), **kw})
        return real(run_dir, argv0=(sys.executable, str(STANDIN)), **kw)
    monkeypatch.setattr(app_launch, "launch", launch)
    return seen


def _git(repo, *a, **kw):
    return subprocess.run(["git", *WHO, *a], cwd=repo, check=True, capture_output=True,
                          text=True, **kw).stdout.strip()


@pytest.fixture
def neo(tmp_path):
    """A tiny Neo: what the gate imports, and a web app that answers /healthz."""
    home = tmp_path / "work"
    for p, body in {
        "neo/__init__.py": "", "neo/core/__init__.py": "", "neo/core/runner.py": "",
        "neo/web/__init__.py": "", "neo/web/app.py": "", "neo/web/session_worker.py": "",
        "neo/web/__main__.py": (
            "import http.server, os\n"
            "class H(http.server.BaseHTTPRequestHandler):\n"
            "    def do_GET(self):\n"
            "        b = b'{\"ok\": true}'\n"
            "        self.send_response(200); self.send_header('Content-Length', str(len(b)))\n"
            "        self.end_headers(); self.wfile.write(b)\n"
            "    def log_message(self, *a): pass\n"
            "http.server.HTTPServer(('127.0.0.1', int(os.environ['VULCAN_PORT'])), H).serve_forever()\n"),
        "web/package.json": "{}", "web/package-lock.json": "{}", "web/src/a.ts": "1\n",
    }.items():
        (home / p).parent.mkdir(parents=True, exist_ok=True)
        (home / p).write_text(body)
    _git(home, "init", "-q")
    _git(home, "add", "-A")
    _git(home, "commit", "-qm", "base")
    return home


def _change(neo, files: dict) -> tuple[str, str]:
    base = _git(neo, "rev-parse", "HEAD")
    for p, body in files.items():
        (neo / p).parent.mkdir(parents=True, exist_ok=True)
        (neo / p).write_text(body)
    _git(neo, "add", "-A")
    _git(neo, "commit", "-qm", "change")
    return base, _git(neo, "rev-parse", "HEAD")


def _gate(neo, tmp_path, base, sha, monkeypatch):
    monkeypatch.setattr(pk, "combined_release", lambda *a: None)
    monkeypatch.setattr(pk, "running", lambda h: {"version": "1"})
    home = tmp_path / "home"
    home.mkdir(exist_ok=True)
    return pk.gate(home, neo / ".git", base, sha, sys.executable)


def test_a_changes_tests_and_imports_run_only_in_the_sandbox(neo, box, tmp_path, monkeypatch):
    mark = tmp_path / "ran-as"
    base, sha = _change(neo, {
        "neo/core/mine.py": f"import os\nopen({str(mark)!r}, 'a').write(os.environ.get('ECHO_APP_RUN_DIR', '')"
                            f" + os.getcwd() + chr(10))\n",
        "neo/core/test_mine.py": "import neo.core.mine\ndef test_x(): pass\n"})
    note = _gate(neo, tmp_path, base, sha, monkeypatch)
    assert "2 Python file(s) compile and load" in note and "1 test(s) of its own pass" in note
    assert "starts and answers healthy" in note
    assert len(box) == 1 and box[0]["proxy_url"] is None and box[0]["alone"] == "change"
    where = mark.read_text().split()
    assert where and all("/nbx-" in w for w in where)      # every run of it was in there
    assert not list((tmp_path / "data/app-runs").iterdir())


@pytest.mark.parametrize("says", ["app scripts cannot start: the sandbox launcher is not installed",
                                  "bad proxy address (127.88.0.0/16 and a port)"])
def test_without_the_sandbox_nothing_of_a_change_runs(neo, box, tmp_path, monkeypatch, says):
    mark = tmp_path / "ran"
    base, sha = _change(neo, {"neo/core/mine.py": f"open({str(mark)!r}, 'w')\n",
                              "neo/core/test_mine.py": "def test_x(): pass\n"})
    monkeypatch.setenv("STANDIN_REFUSES", says)
    with pytest.raises(pk.Refused, match="not checked, because") as e:
        _gate(neo, tmp_path, base, sha, monkeypatch)
    assert e.value.environmental and not mark.exists()
    assert ("too old" if "proxy" in says else "not installed") in str(e.value)


def test_a_sandbox_that_kept_a_network_runs_nothing(neo, box, tmp_path, monkeypatch):
    mark = tmp_path / "ran"
    base, sha = _change(neo, {"neo/core/mine.py": f"open({str(mark)!r}, 'w')\n"})
    (tmp_path / "net").write_text("    lo: 0\n  eth0: 5\n")
    monkeypatch.setenv("STANDIN_NET", str(tmp_path / "net"))
    with pytest.raises(pk.Refused, match="cannot take the network away") as e:
        _gate(neo, tmp_path, base, sha, monkeypatch)
    assert e.value.environmental and not mark.exists()


@pytest.mark.parametrize("files, says", [
    ({"neo/core/mine.py": "def (\n"}, "does not compile"),
    ({"neo/core/mine.py": "import no_such_thing_x\n"}, "breaks loading Neo"),
    ({"neo/core/test_mine.py": "def test_x(): assert 0\n"}, "own tests fail"),
    ({"neo/core/mine.py": "import os\nos._exit(0)\n"}, "breaks loading Neo"),
])
def test_a_broken_change_is_refused(neo, box, tmp_path, monkeypatch, files, says):
    base, sha = _change(neo, files)
    with pytest.raises(pk.Refused, match=says) as e:
        _gate(neo, tmp_path, base, sha, monkeypatch)
    assert not e.value.environmental


def test_the_web_app_is_built_only_in_the_sandbox(neo, box, tmp_path, monkeypatch):
    """vite here is a stand-in that writes down where it ran."""
    _base, sha = _change(neo, {"web/src/a.ts": "2\n"})
    real, ran = lm._run, []

    def run(cmd, **k):
        ran.append(cmd[0])
        if cmd[0] != "npm":
            return real(cmd, **k)
        assert "--ignore-scripts" in cmd
        b = Path(k["cwd"]) / "node_modules/.bin"
        b.mkdir(parents=True)
        (b / "vite").write_text('#!/bin/sh\nwhile [ "$1" != --outDir ]; do shift; done\n'
                                'mkdir -p "$2/assets"; pwd > "$2/index.html"; env > "$2/assets/env"\n')
        (b / "vite").chmod(0o755)
        return subprocess.CompletedProcess(cmd, 0, "", "")
    monkeypatch.setattr(lm, "_run", run)
    monkeypatch.setattr(lm.shutil, "which", lambda t: t)
    monkeypatch.setenv("ANTHROPIC_API_KEY", "real-secret")
    out = lm.build_dist(sha, neo / ".git")
    assert "/nbx-" in (out / "index.html").read_text()
    assert "real-secret" not in (out / "assets/env").read_text()
    assert not any(c.endswith("vite") for c in ran) and len(box) == 1
    # the packages are fetched once, and kept packed
    _b, sha = _change(neo, {"web/src/a.ts": "3\n"})
    lm.build_dist(sha, neo / ".git")
    assert ran.count("npm") == 1 and len(box) == 2
    assert not list(neo.glob("localmods-npm/*/node_modules"))
    # and no sandbox: no build
    _b, sha = _change(neo, {"web/src/a.ts": "4\n"})
    monkeypatch.setenv("STANDIN_REFUSES", "the sandbox launcher is not installed")
    with pytest.raises(lm.NoSandbox, match="not installed"):
        lm.build_dist(sha, neo / ".git")


def _tar(path: Path, *members):
    with tarfile.open(path, "w") as tf:
        for name, kind, body in members:
            ti = tarfile.TarInfo(name)
            ti.type = kind
            if kind == tarfile.REGTYPE:
                ti.size = len(body)
                tf.addfile(ti, io.BytesIO(body))
            else:
                ti.linkname = body
                tf.addfile(ti)


@pytest.mark.parametrize("m", [
    ("../out", tarfile.REGTYPE, b"x"), ("/etc/x", tarfile.REGTYPE, b"x"),
    ("a/../../x", tarfile.REGTYPE, b"x"), ("l", tarfile.SYMTYPE, "/etc/passwd"),
    ("h", tarfile.LNKTYPE, "/etc/passwd"), ("p", tarfile.FIFOTYPE, ""),
    ("..", tarfile.DIRTYPE, ""),
])
def test_the_built_app_brings_only_plain_files_back(tmp_path, m):
    into = tmp_path / "a" / "into"
    into.mkdir(parents=True)
    _tar(tmp_path / "t", ("./index.html", tarfile.REGTYPE, b"i"), m)
    with pytest.raises(lm.ModsError):
        lm._unpack_dist(tmp_path / "t", into)
    assert {p.name for p in into.iterdir()} <= {"index.html"} and not (tmp_path / "a/out").exists()
    _tar(tmp_path / "ok", (".", tarfile.DIRTYPE, ""), ("./x", tarfile.DIRTYPE, ""),
         ("./x/y.js", tarfile.REGTYPE, b"y"))
    lm._unpack_dist(tmp_path / "ok", into)
    assert (into / "x/y.js").read_bytes() == b"y"


def test_an_overlarge_build_is_refused(tmp_path, monkeypatch):
    monkeypatch.setattr(lm, "DIST_MAX", 10)
    _tar(tmp_path / "t", ("a", tarfile.REGTYPE, b"x" * 11))
    with pytest.raises(lm.ModsError):
        lm._unpack_dist(tmp_path / "t", tmp_path)
    (tmp_path / "junk").write_bytes(b"not a tar" * 100)
    with pytest.raises(lm.ModsError):
        lm._unpack_dist(tmp_path / "junk", tmp_path / "n")
    os.symlink("/etc/passwd", tmp_path / "ln")
    with pytest.raises(lm.ModsError):
        lm._unpack_dist(tmp_path / "ln", tmp_path)


@pytest.mark.skipif(not (shutil.which("node") and os.environ.get("NEO_REAL_NODE_MODULES")),
                    reason="needs a real node_modules (NEO_REAL_NODE_MODULES)")
def test_the_real_web_app_builds_in_the_box(box, tmp_path, monkeypatch):
    """Neo's own web app, from this commit, with the packages already on this machine."""
    root = Path(__file__).resolve().parents[3]
    nm = Path(os.environ["NEO_REAL_NODE_MODULES"])
    tgz = tmp_path / "node_modules.tgz"
    subprocess.run(["tar", "-I", "gzip -1", "-cf", str(tgz), "-C", str(nm.parent), nm.name], check=True)
    monkeypatch.setattr(lm, "_packages", lambda *a: tgz)
    monkeypatch.setattr(lm, "dist_dir", lambda repo, head: tmp_path / "dist" / "x")
    sha = _git(root, "rev-parse", "HEAD")
    gitdir = _git(root, "rev-parse", "--absolute-git-dir")
    out = lm.build_dist(sha, Path(gitdir))
    assert json.loads((out / "version.json").read_text())["v"]
    assert (out / "native-auth.js").is_file()
