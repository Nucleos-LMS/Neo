"""An INSTALLED Neo, end to end: the real package, the real updater, the real
web app and the real promotion engine, on a throwaway box in a temp dir.

This is the test that was missing, when production moved to the
packaged install: every suite ran inside a git checkout, so nothing noticed
that Approve & ship, selfmod_ship and local changes across releases all need
one. Nothing here is mocked except what needs root: systemd (processes are
started and killed directly) and the venv build (this interpreter's is used).

The package is built from NEO_INSTALLED_TEST_REF (default HEAD): commit first.
"""
from __future__ import annotations

import base64
import contextlib
import importlib.util
import json
import os
import re
import shutil
import signal
import socket
import sqlite3
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
import uuid
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[3]
OWNER = "owner@example.com"
SECRET = "installed-test-secret-0123456789abcdef"
PROBE = "neo/core/config.py"
UPSTREAM = "neo/core/units.py"

itsdangerous = pytest.importorskip("itsdangerous")
pytest.importorskip("cryptography")


def _load(name: str, rel: str):
    spec = importlib.util.spec_from_file_location(name, ROOT / rel)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


nu = _load("neo_update_installed_e2e", "neo/install/neo_update.py")


class Box:
    """One throwaway server. ``updater()`` stands in for neo-updater.path."""

    def __init__(self, tmp: Path, artifacts: dict, pub: Path, updater=None):
        self.tmp, self.artifacts = tmp, artifacts
        self.L = nu.Layout(str(tmp / "opt"), str(tmp / "var"), str(tmp / "etc"))
        self.L.etc.mkdir(parents=True)
        self.L.data.mkdir(parents=True)
        shutil.copy(pub, self.L.pubkey)
        with socket.socket() as s:
            s.bind(("127.0.0.1", 0))
            self.port = s.getsockname()[1]
        self.cgroup = uuid.uuid4().hex
        # No child of the box may reach this machine's real services.
        stub = tmp / "bin"
        stub.mkdir()
        for name in ("sudo", "systemctl", "systemd-run", "runuser"):
            (stub / name).write_text("#!/bin/sh\necho 'not on the test box' >&2\nexit 1\n")
            (stub / name).chmod(0o755)
        # ...but the sandbox launcher has a stand-in without the isolation.
        (stub / "sudo").write_text(
            "#!/bin/sh\ncase \"$2\" in */neo_app_launcher) ;; *) echo 'not on the test box' >&2; exit 1;; esac\n"
            f"STANDIN_PYTHON='{sys.executable}' exec '{sys.executable}' "
            f"'{Path(__file__).with_name('standin_launcher.py')}' \"$3\" \"$4\" \"$5\"\n")
        self.env = {
            "PATH": f"{stub}:/usr/local/bin:/usr/bin:/bin", "LANG": "C.UTF-8",
            "HOME": str(tmp / "home"), "TMPDIR": str(tmp / "t"), "VULCAN_ENV": "test",
            "VULCAN_HOST": "127.0.0.1", "VULCAN_PORT": str(self.port),
            "VULCAN_SESSION_SECRET": SECRET, "PYTHONDONTWRITEBYTECODE": "1",
            "NEO_HOME": str(self.L.current), "NEO_DATA": str(self.L.data),
            "NEO_ENV_FILE": str(self.L.env_file), "NEO_PROMOTE_NO_GITHUB": "1",
        }
        (tmp / "home").mkdir()
        (tmp / "t").mkdir()
        self.L.env_file.write_text("".join(
            f"{k}={v}\n" for k, v in self.env.items()
            if k.startswith(("VULCAN_", "NEO_"))))
        self.ops = LocalOps(self)
        self.log: list[str] = []
        self.up = (updater or nu).Updater(self.L, ops=self.ops, log=self.log.append)
        self._stop = threading.Event()
        self._thread = None

    # -- what systemd does
    def updater(self):
        def loop():
            while not self._stop.is_set():
                if self.L.request_file.exists():
                    req = nu.read_request(self.L.request_file)
                    self.L.request_file.unlink()
                    self.readonly(False)
                    if req.get("action") == "apply-local":
                        self.up.apply_local(req)
                time.sleep(0.2)
        self._thread = threading.Thread(target=loop, daemon=True)
        self._thread.start()

    def readonly(self, on: bool):
        """Installed code belongs to root: Neo itself may read it, never write.
        The updater (root) is not bound by that, so it lifts this to copy."""
        for d, dirs, files in os.walk(self.L.releases):
            for n in [d] + [os.path.join(d, f) for f in files]:
                if not os.path.islink(n):
                    m = os.stat(n).st_mode & 0o7777
                    os.chmod(n, m & ~0o222 if on else m | 0o200)

    def close(self):
        self._stop.set()
        if self._thread:
            self._thread.join(120)
        self.ops.stop_units()
        self.readonly(False)

    # -- what a person or a turn does
    def install(self, ver: str, first: bool = False) -> dict:
        self.readonly(False)
        tar, sig = self.artifacts[ver]
        return self.up.install_artifact(tar, sig, first_install=first)

    def seed(self, mods: bool = True):
        c = sqlite3.connect(self.L.state_db, timeout=30)
        c.execute("INSERT OR REPLACE INTO org_kv(key, value) VALUES ('allow_neo_mods', ?)",
                  (json.dumps(mods),))
        c.execute("INSERT OR IGNORE INTO users(id, email, name, role, is_primary, created_at)"
                  " VALUES (?, ?, 'Owner', 'owner', 1, ?)",
                  (uuid.uuid4().hex, OWNER, int(time.time())))
        c.commit()
        c.close()

    def sql(self, q: str, *a):
        c = sqlite3.connect(f"file:{self.L.state_db}?mode=ro", uri=True, timeout=30)
        try:
            return c.execute(q, a).fetchall()
        finally:
            c.close()

    def api(self, method: str, path: str, body: dict | None = None) -> tuple[int, dict]:
        cookie = itsdangerous.TimestampSigner(SECRET).sign(
            base64.b64encode(json.dumps({"user": {"email": OWNER, "name": "Owner"}}).encode()))
        origin = f"http://127.0.0.1:{self.port}"
        req = urllib.request.Request(
            origin + path, method=method, data=json.dumps(body).encode() if body else None,
            headers={"Cookie": f"vulcan_session={cookie.decode()}", "Origin": origin,
                     "Content-Type": "application/json"})
        try:
            with urllib.request.urlopen(req, timeout=300) as r:
                return r.status, json.loads(r.read() or b"{}")
        except urllib.error.HTTPError as e:
            raw = e.read()
            with contextlib.suppress(ValueError):
                return e.code, json.loads(raw)
            return e.code, {"raw": raw[:500].decode("utf-8", "replace")}

    def tool(self, *args: str, timeout: int = 900) -> subprocess.CompletedProcess:
        cur = self.L.current
        return subprocess.run([str(cur / ".venv/bin/python"), *args], cwd=str(cur), env=self.env,
                              capture_output=True, text=True, timeout=timeout)

    def ship(self, name: str, patch: str, *extra: str) -> tuple[subprocess.CompletedProcess, str]:
        """What a turn runs: selfmod_ship, up to the approval card."""
        self.readonly(True)
        script = self.tmp / f"{name}.py"
        script.write_text("import os, pathlib\nW = pathlib.Path(os.environ['WORKTREE'])\n" + patch)
        r = self.tool("tools/selfmod_ship.py", "--name", name, "--authorized-by", OWNER, "--task", "1",
                      "--patch-script", str(script), "--message", f"Test change {name}", *extra)
        branches = self.git("for-each-ref", "--format=%(refname:short)", f"refs/heads/selfmod/{name}*")
        return r, branches.split("\n")[0]

    def git(self, *args: str) -> str:
        r = subprocess.run(["git", "--git-dir", str(self.L.data / "src.git"), *args],
                           capture_output=True, text=True, env=self.env)
        return r.stdout.strip()

    def approve(self, branch: str) -> tuple[int, dict]:
        """The tap on the card."""
        return self.api("POST", "/api/selfmod/promote",
                        {"branch": branch, "sha": self.git("rev-parse", branch)})

    def settled(self, branch: str, secs: int = 400) -> tuple[str, str]:
        end = time.time() + secs
        rows = []
        while time.time() < end:
            rows = self.sql("SELECT status, detail FROM selfmod_promotions WHERE branch = ?"
                            " ORDER BY id DESC LIMIT 1", branch)
            if rows and rows[0][0] not in ("approved", "asked"):
                time.sleep(1)
                return rows[0]
            time.sleep(0.5)
        logs = "\n".join(p.read_text(errors="replace")[-3000:]
                         for p in self.L.data.glob("promote/logs/promote-app-*.log"))
        raise AssertionError(f"never settled: {rows}\n{logs}\n{self.log[-20:]}")

    def running_text(self, rel: str) -> str:
        return (self.L.current / rel).read_text()

    def healthy(self) -> bool:
        return self.ops.health(30)[0]


class LocalOps(nu.SystemOps):
    """The real ops with systemd replaced by a process we start and kill."""

    def __init__(self, box: Box):
        super().__init__(box.L)
        self.box = box

    def stop_units(self):
        # systemd kills the unit's whole cgroup, and the promotion engine the
        # app started is in it: the mark is in their environment.
        mark = f"NEO_TEST_CGROUP={self.box.cgroup}".encode()
        for _ in range(100):
            alive = []
            for d in Path("/proc").iterdir():
                if d.name.isdigit():
                    try:
                        if (mark in (d / "environ").read_bytes().split(b"\0")
                                and b") Z " not in (d / "stat").read_bytes()):
                            alive.append(int(d.name))
                    except OSError:
                        continue
            for pid in alive:
                with contextlib.suppress(OSError):
                    os.kill(pid, signal.SIGKILL)
            if not alive:
                return
            time.sleep(0.1)
        raise nu.UpdateError("could not stop the test box")

    def render_units(self, release):
        return []

    def start_units(self):
        cur = self.layout.current
        with open(self.box.tmp / "web.log", "ab") as fh:
            self.proc = subprocess.Popen(
                [str(cur / ".venv/bin/python"), "-m", "neo.web"], cwd=str(cur), stdout=fh,
                stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL, start_new_session=True,
                env={**self.box.env, "NEO_TEST_CGROUP": self.box.cgroup})

    def health(self, timeout=60):
        end, last = time.monotonic() + timeout, ""
        while time.monotonic() < end:
            if self.proc.poll() is not None:
                return False, (f"neo-web exited {self.proc.returncode}: "
                               + (self.box.tmp / "web.log").read_text(errors="replace")[-600:])
            try:
                with urllib.request.urlopen(
                        f"http://127.0.0.1:{self.box.port}/healthz", timeout=5) as r:
                    body = json.loads(r.read())
                if body.get("ok"):
                    return True, json.dumps(body)
                last = json.dumps(body)
            except Exception as e:  # noqa: BLE001
                last = repr(e)
            time.sleep(0.3)
        return False, last

    def as_service_user(self, cmd, *, timeout, **kw):
        return subprocess.run(cmd, cwd="/", env=self.box.env, timeout=timeout, **kw)


# ---------------------------------------------------------------- fixtures

V0 = "2030.12.01.1"
V1, V2, V3 = "2031.01.01.1", "2031.01.02.1", "2031.01.03.1"


@pytest.fixture(scope="module")
def packages(tmp_path_factory):
    """V1 = this commit. V2 = V1 + an upstream edit far from the local ones.
    V3 = V1 + an upstream edit to the very line the local change edits."""
    out = tmp_path_factory.mktemp("pkg")
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}

    def git(*a, **kw):
        return subprocess.run(["git", *a], cwd=ROOT, check=True, capture_output=True,
                              text=True, env={**env, **kw}).stdout.strip()

    def variant(path: str, edit) -> str:
        ref = os.environ.get("NEO_INSTALLED_TEST_REF") or "HEAD"
        idx = {"GIT_INDEX_FILE": str(out / uuid.uuid4().hex)}
        git("read-tree", ref, **idx)
        f = out / "blob"
        f.write_text(edit(git("show", f"{ref}:{path}") + "\n"))
        git("update-index", "--cacheinfo", f"100644,{git('hash-object', '-w', str(f))},{path}", **idx)
        who = {f"GIT_{r}_{k}": "t@example.com" for r in ("AUTHOR", "COMMITTER") for k in ("NAME", "EMAIL")}
        return git("commit-tree", git("write-tree", **idx), "-p", ref, "-m", "variant", **who)

    tool = [sys.executable, str(ROOT / "neo/install/build_test_artifact.py")]
    k = json.loads(subprocess.run([*tool, "keygen", "--out", str(out / "key")], check=True,
                                  capture_output=True, text=True).stdout)
    key = next(p for p in (out / "key").iterdir() if str(p) != k["public_key"])
    arts = {}
    old = os.environ.get("NEO_INSTALLED_TEST_FROM")
    for ver, ref in (*([(V0, old)] if old else []),
                     (V1, os.environ.get("NEO_INSTALLED_TEST_REF") or "HEAD"),
                     (V2, variant(UPSTREAM, lambda s: s + "\nUPSTREAM_V2 = True\n")),
                     (V3, variant(PROBE, lambda s: s.rstrip("\n") + "\nPROBE = 'upstream'\n"))):
        r = subprocess.run([*tool, "build", "--ref", ref, "--version", ver, "--key", str(key),
                            "--out", str(out), "--spa", "skip"], capture_output=True, text=True, env=env)
        assert r.returncode == 0, r.stderr[-2000:]
        d = json.loads(r.stdout.strip().splitlines()[-1])
        arts[ver] = (Path(d["artifact"]), Path(d["sig"]))
    return arts, Path(k["public_key"])


def _own_venv(monkeypatch, mod):
    def venv_of_this_interpreter(release, manifest, layout, run=None, voice=None):
        link = release / ".venv"
        if not link.is_symlink():
            os.symlink(sys.prefix, link)
        return {}
    monkeypatch.setattr(mod, "ensure_venvs", venv_of_this_interpreter)
    monkeypatch.setattr(mod, "DRAIN_SECS", 0)


@pytest.fixture
def box(packages, monkeypatch):
    import tempfile
    tmp = Path(tempfile.mkdtemp(prefix="nbox-", dir="/tmp"))   # short: unix sockets live here
    arts, pub = packages

    _own_venv(monkeypatch, nu)
    b = Box(tmp, arts, pub)
    try:
        assert b.install(V1, first=True)["ok"]
        b.seed()
        b.updater()
        yield b
    finally:
        b.close()
        shutil.rmtree(tmp, ignore_errors=True)


ADD_PROBE = f"p = W / {PROBE!r}\np.write_text(p.read_text().rstrip('\\n') + \"\\nPROBE = 'local'\\n\")\n"


def _shipped(box, name="probe", patch=ADD_PROBE) -> str:
    r, branch = box.ship(name, patch)
    assert r.returncode == 0, r.stdout[-3000:] + r.stderr[-3000:]
    assert "[DRAFT_CARD:" in r.stdout and branch.startswith(f"selfmod/{name}")
    code, body = box.api("GET", "/api/selfmod/pending")
    assert code == 200 and branch in json.dumps(body["branches"]), body
    code, body = box.approve(branch)
    assert code == 200, body
    status, detail = box.settled(branch)
    assert status == "promoted", (detail, box.log[-15:])
    return branch


# ---------------------------------------------------------------- the tests

def test_a_change_ships_from_card_tap_to_running_code_and_survives_releases(box):
    assert not (box.L.current / ".git").exists()
    assert "PROBE" not in box.running_text(PROBE)
    branch = _shipped(box)

    # running, and healthy, with the release itself untouched
    assert "PROBE = 'local'" in box.running_text(PROBE)
    assert box.L.current_version() == f"{V1}+local.1" and box.healthy()
    assert "PROBE" not in (box.L.releases / V1 / PROBE).read_text()
    man = json.loads(box.running_text("MANIFEST.json"))
    assert box.git("rev-parse", "local") == man["local"]["head"]
    assert OWNER in box.git("log", "-1", "--format=%B", "local")
    assert not box.git("for-each-ref", f"refs/heads/{branch}")          # retired
    code, body = box.api("GET", "/api/selfmod/pending")
    assert code == 200 and not body["branches"], body

    # a second change stacks on the first
    _shipped(box, "second", "(W / 'neo/core/second_mod.py').write_text('X = 2\\n')\n")
    assert box.L.current_version() == f"{V1}+local.2"
    assert "PROBE = 'local'" in box.running_text(PROBE)

    # a new release arrives: both changes come along
    assert box.install(V2)["ok"], box.log[-10:]
    assert box.L.current_version().startswith(f"{V2}+local.")
    assert "PROBE = 'local'" in box.running_text(PROBE)
    assert box.running_text("neo/core/second_mod.py") == "X = 2\n"
    assert "UPSTREAM_V2" in box.running_text(UPSTREAM)
    # ...and the next change still ships on top of it
    _shipped(box, "third", "(W / 'neo/core/third_mod.py').write_text('X = 3\\n')\n")
    assert "PROBE = 'local'" in box.running_text(PROBE)

    # a release that edits the same line stops, changing nothing
    before = box.L.current_version()
    with pytest.raises(nu.Paused):
        box.install(V3)
    assert box.L.current_version() == before and box.healthy()
    assert "PROBE = 'local'" in box.running_text(PROBE)

    # ...until a version that keeps both is approved
    work = box.L.data / "combined"
    r = box.tool("tools/neo_packaged.py", "combine", "--dir", str(work))
    assert r.returncode == 0, r.stdout + r.stderr
    got = json.loads(r.stdout.strip().splitlines()[-1])
    assert got["conflicts"] == [PROBE] and got["release"] == V3
    text = (work / PROBE).read_text()
    (work / PROBE).write_text(re.sub(r"<{7}.*?>{7}[^\n]*\n", "PROBE = 'both'\n", text, flags=re.S))
    r = box.tool("tools/neo_packaged.py", "combine-done", "--dir", str(work),
                 "--authorized-by", OWNER, "--task", "1")
    assert r.returncode == 0, r.stdout[-3000:] + r.stderr[-3000:]
    assert box.L.current_version() == before                    # nothing without the tap
    code, body = box.approve(got["branch"])
    assert code == 200, body
    status, detail = box.settled(got["branch"])
    assert status == "promoted", (detail, box.log[-15:])
    assert box.L.current_version().startswith(f"{V3}+local.") and box.healthy()
    assert "PROBE = 'both'" in box.running_text(PROBE)
    assert box.running_text("neo/core/second_mod.py") == "X = 2\n"
    assert box.running_text("neo/core/third_mod.py") == "X = 3\n"
    # and an ordinary change ships on top of that
    _shipped(box, "fourth", "(W / 'neo/core/fourth_mod.py').write_text('X = 4\\n')\n")
    assert "PROBE = 'both'" in box.running_text(PROBE)


def test_a_change_that_breaks_neo_only_once_live_is_undone(box):
    """The boot check runs on empty data; this one breaks on the real data."""
    r, branch = box.ship("breaks-live", (
        "p = W / 'neo/web/__main__.py'\n"
        "p.write_text(p.read_text().replace('def main() -> None:\\n',\n"
        f"    'def main() -> None:\\n    if os.environ.get(\"NEO_DATA\") == \"{box.L.data}\":\\n"
        "        raise SystemExit(\"broken on live data\")\\n', 1))\n"))
    assert r.returncode == 0, r.stdout[-3000:] + r.stderr[-3000:]
    code, body = box.approve(branch)
    assert code == 200, body
    status, detail = box.settled(branch)
    assert status == "rolled_back" and "exited" in detail, detail
    assert box.L.current_version() == V1 and box.healthy()
    assert "broken on live data" not in box.running_text("neo/web/__main__.py")
    # the bad change is not part of what the next one builds on
    _shipped(box, "after", "(W / 'neo/core/after_mod.py').write_text('X = 1\\n')\n")
    assert "broken on live data" not in box.running_text("neo/web/__main__.py")


@pytest.mark.parametrize("name,patch,why", [
    ("syntax", "(W / 'neo/core/config.py').write_text('def (:\\n')\n", "does not compile"),
    ("wont-start", "p = W / 'neo/web/app.py'\np.write_text(p.read_text() + '\\nraise RuntimeError(\"no\")\\n')\n",
     "breaks loading Neo"),
    ("installer", "p = W / 'neo/install/neo_update.py'\np.write_text(p.read_text() + '\\n# x\\n')\n",
     "only a Neo release may change"),
    ("own-test", "(W / 'neo/core/test_mine.py').write_text('def test_x():\\n    assert 0\\n')\n",
     "own tests fail"),
])
def test_a_bad_change_is_refused_before_anyone_is_asked(box, name, patch, why):
    r, _branch = box.ship(name, patch)
    assert r.returncode != 0
    assert why in r.stdout + r.stderr, r.stdout[-2000:] + r.stderr[-2000:]
    assert box.L.current_version() == V1


def test_with_the_setting_off_nothing_ships(box):
    box.seed(mods=False)
    r, branch = box.ship("off", ADD_PROBE)
    assert r.returncode != 0 and "off on this server" in r.stdout + r.stderr
    assert not branch


def test_several_changes_approved_in_one_tap_all_ship(box):
    """...with one restart, and one that clashes is left out by name."""
    patches = {"one": "(W / 'neo/core/one_mod.py').write_text('X = 1\\n')\n",
               "two": ADD_PROBE,
               "three": ADD_PROBE.replace("'local'", "'other'")}
    branches = {}
    for n, patch in patches.items():
        r, branches[n] = box.ship(n, patch)
        assert r.returncode == 0, r.stdout[-3000:] + r.stderr[-3000:]
    code, body = box.api("POST", "/api/selfmod/promote_batch", {"branches": [
        {"branch": b, "sha": box.git("rev-parse", b)} for b in branches.values()]})
    assert code == 200, body
    assert box.settled(branches["one"])[0] == "promoted", box.log[-15:]
    assert box.settled(branches["two"])[0] == "promoted", box.log[-15:]
    status, detail = box.settled(branches["three"])
    assert status == "refused" and "clashes" in detail and PROBE in detail, detail
    assert box.L.current_version() == f"{V1}+local.1" and box.healthy()
    assert box.running_text("neo/core/one_mod.py") == "X = 1\n"
    assert "PROBE = 'local'" in box.running_text(PROBE)
    # the two are still separate changes, and both survive a release
    assert len(box.git("rev-list", "--first-parent", "--merges", "local").split()) == 2
    assert box.install(V2)["ok"], box.log[-10:]
    assert box.running_text("neo/core/one_mod.py") == "X = 1\n"
    assert "PROBE = 'local'" in box.running_text(PROBE)


@pytest.mark.skipif(not (shutil.which("npm") and os.environ.get("NEO_INSTALLED_TEST_WEB")),
                    reason="downloads the web dependencies; set NEO_INSTALLED_TEST_WEB=1")
def test_a_web_app_change_is_built_and_served(box):
    _shipped(box, "web", "p = W / 'web/index.html'\n"
             "p.write_text(p.read_text().replace('</head>', '<meta name=\"probe\" content=\"local\"></head>', 1))\n")
    assert 'content="local"' in box.running_text("web/dist/index.html")
    # a server-only change afterwards keeps it
    _shipped(box, "afterweb", ADD_PROBE)
    assert 'content="local"' in box.running_text("web/dist/index.html")


def test_nothing_runs_without_an_open_approval(box):
    r, branch = box.ship("sneaky", ADD_PROBE)
    assert r.returncode == 0
    box.L.request_file.write_text(json.dumps({
        "action": "apply-local", "branch": branch, "sha": box.git("rev-parse", branch),
        "approval_id": 1, "by": OWNER}))
    end = time.time() + 60
    while time.time() < end and not any("no open approval" in x for x in box.log):
        time.sleep(0.2)
    assert any("no open approval" in x for x in box.log), box.log[-10:]
    assert box.L.current_version() == V1 and box.healthy()


@pytest.mark.skipif(not os.environ.get("NEO_INSTALLED_TEST_FROM"),
                    reason="NEO_INSTALLED_TEST_FROM names the commit an existing server runs")
def test_an_existing_server_upgrades_with_its_own_updater_then_ships(packages, monkeypatch, tmp_path):
    """The updater already on the server installs this release, so it must
    accept it; from then on the new one is in charge."""
    import tempfile
    old_ref = os.environ["NEO_INSTALLED_TEST_FROM"]
    src = tmp_path / "old_neo_update.py"
    src.write_text(subprocess.run(["git", "show", f"{old_ref}:neo/install/neo_update.py"], cwd=ROOT,
                                  check=True, capture_output=True, text=True).stdout)
    old = _load("neo_update_old", str(src))
    _own_venv(monkeypatch, old)
    _own_venv(monkeypatch, nu)
    arts, pub = packages
    tmp = Path(tempfile.mkdtemp(prefix="nbox-", dir="/tmp"))
    b = Box(tmp, arts, pub, updater=old)
    try:
        assert b.install(V0, first=True)["ok"]
        b.seed()
        r = b.tool("tools/selfmod_ship.py", "--name", "x", "--authorized-by", OWNER, "--task", "1")
        assert r.returncode != 0                   # what the old release could not do
        # the old updater checks every unit template of the new release too
        new = b.L.releases / V1
        assert b.install(V1)["ok"], b.log[-10:]
        sd = tmp_path / "systemd"
        sd.mkdir()
        optional = [t.name for t in (new / "neo/install/units/optional").iterdir()]
        for n in optional:
            (sd / n).write_text("")
        assert set(optional) <= set(old.render_units(new, b.L, "neo", systemd_dir=sd))
        assert b.L.current_version() == V1 and b.healthy()
        assert (b.L.root / "bin/neo_update.py").read_text() == (new / "neo/install/neo_update.py").read_text()
        b.up = nu.Updater(b.L, ops=b.ops, log=b.log.append)
        b.updater()
        _shipped(b)
        assert "PROBE = 'local'" in b.running_text(PROBE)
    finally:
        b.close()
        shutil.rmtree(tmp, ignore_errors=True)
